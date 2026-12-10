import asyncio
import hashlib
import html
import json
import logging
import os
import re
import secrets
import urllib.parse
import urllib.request
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAX_TRACKS = 300
MAX_AUDIO_SIZE = 48 * 1024 * 1024
SEARCH_TIMEOUT = 18
JAMENDO_CLIENT_ID = os.getenv("JAMENDO_CLIENT_ID", "").strip()
WEBHOOK_PATH = "/telegram/webhook"
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("track-list-bot")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Set it in the hosting environment.")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
PENDING: dict[tuple[int, int], dict] = {}
USER_SETTINGS: dict[int, dict] = {}
CUSTOM_SOURCES: dict[int, list[dict]] = {}
ADD_SOURCE_WAIT: set[int] = set()
PAGE_SIZE = 8
SEARCH_POOL = ThreadPoolExecutor(max_workers=12)

# Built-in sources: key -> (label, default_enabled, is_preview)
BUILTIN_SOURCES = {
    "deezer": ("Deezer (превью 30с)", True, True),
    "itunes": ("iTunes (превью 30с)", True, True),
    "freetouse": ("Free To Use", True, False),
    "jamendo": ("Jamendo", True, False),
    "archive": ("Internet Archive", False, False),
}


def user_settings(user_id: int) -> dict:
    defaults = {key: enabled for key, (_, enabled, _) in BUILTIN_SOURCES.items()}
    settings = USER_SETTINGS.setdefault(user_id, defaults.copy())
    for key, default in defaults.items():
        settings.setdefault(key, default)
    return settings


def settings_keyboard(user_id: int) -> InlineKeyboardMarkup:
    settings = user_settings(user_id)
    rows = []
    for key, (label, _, _) in BUILTIN_SOURCES.items():
        mark = "🟢" if settings.get(key, True) else "⚪"
        rows.append([InlineKeyboardButton(text=f"{mark} {label}", callback_data=f"src:{key}")])
    rows.append([InlineKeyboardButton(text="➕ Добавить свой источник", callback_data="src:add")])
    for index, source in enumerate(CUSTOM_SOURCES.get(user_id, [])):
        mark = "🟢" if source.get("enabled", True) else "⚪"
        rows.append([
            InlineKeyboardButton(
                text=f"{mark} {source['name'][:24]}",
                callback_data=f"src:custom:{index}"
            ),
            InlineKeyboardButton(text="🗑", callback_data=f"src:del:{index}")
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_text(user_id: int) -> str:
    settings = user_settings(user_id)
    enabled = sum(1 for key in BUILTIN_SOURCES if settings.get(key, True))
    custom_count = len(CUSTOM_SOURCES.get(user_id, []))
    return (
        "⚙️ <b>НАСТРОЙКИ ПОИСКА</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Встроенные источники: <b>{enabled}/{len(BUILTIN_SOURCES)} включено</b>\n"
        f"Собственные источники: <b>{custom_count}/5</b>\n\n"
        "<b>Deezer / iTunes</b> — 30-секундные превью (находят почти всё).\n"
        "<b>Free To Use / Jamendo / Archive</b> — полные треки, но покрытие меньше.\n\n"
        "<i>Нажми на источник, чтобы включить/выключить.</i>"
    )
