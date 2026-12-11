import asyncio
import base64
import hashlib
import html
import logging
import os
import re
import secrets
import sqlite3
import urllib.parse

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

from search_sources import (
    CUSTOM_SOURCES, find_candidates, download_candidate, download_cover,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAX_TRACKS = 300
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
ADD_YANDEX_TOKEN_WAIT: set[int] = set()
TOKEN_DB_PATH = os.getenv('TOKEN_DB_PATH', 'user_tokens.sqlite3')
TOKEN_CIPHER = Fernet(base64.urlsafe_b64encode(hashlib.pbkdf2_hmac('sha256', BOT_TOKEN.encode('utf-8'), b'toska-yandex-token-v1', 200000, dklen=32)))
ADD_SOURCE_WAIT: set[int] = set()
PAGE_SIZE = 8

def init_token_db():
    with sqlite3.connect(TOKEN_DB_PATH) as db:
        db.execute("CREATE TABLE IF NOT EXISTS user_tokens (user_id INTEGER PRIMARY KEY, yandex_token TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    try:
        os.chmod(TOKEN_DB_PATH, 0o600)
    except OSError:
        pass

def get_yandex_token(user_id: int) -> str | None:
    with sqlite3.connect(TOKEN_DB_PATH) as db:
        row = db.execute("SELECT yandex_token FROM user_tokens WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        return None
    try:
        return TOKEN_CIPHER.decrypt(row[0].encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError, ValueError):
        log.warning("Stored Yandex token could not be decrypted for user %s", user_id)
        return None

def save_yandex_token(user_id: int, token: str):
    with sqlite3.connect(TOKEN_DB_PATH) as db:
        db.execute("INSERT INTO user_tokens(user_id, yandex_token, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) ON CONFLICT(user_id) DO UPDATE SET yandex_token=excluded.yandex_token, updated_at=CURRENT_TIMESTAMP", (user_id, TOKEN_CIPHER.encrypt(token.encode('utf-8')).decode('ascii')))

def delete_yandex_token(user_id: int):
    with sqlite3.connect(TOKEN_DB_PATH) as db:
        db.execute("DELETE FROM user_tokens WHERE user_id = ?", (user_id,))

init_token_db()

BUILTIN_SOURCES = {
    "deezer": ("Deezer (превью 30с)", True),
    "itunes": ("iTunes (превью 30с)", True),
    "freetouse": ("Free To Use", True),
    "jamendo": ("Jamendo", True),
    "archive": ("Internet Archive", False),
}


def user_settings(user_id: int) -> dict:
    defaults = {k: v[1] for k, v in BUILTIN_SOURCES.items()}
    s = USER_SETTINGS.setdefault(user_id, defaults.copy())
    for k, d in defaults.items():
        s.setdefault(k, d)
    return s


def settings_keyboard(user_id: int) -> InlineKeyboardMarkup:
    settings = user_settings(user_id)
    rows = []
    for key, (label, _) in BUILTIN_SOURCES.items():
        mark = "🟢" if settings.get(key, True) else "⚪"
        rows.append([InlineKeyboardButton(text=f"{mark} {label}", callback_data=f"src:{key}")])
    token_status = "🟢 подключён" if get_yandex_token(user_id) else "⚪ не добавлен"
    rows.append([InlineKeyboardButton(text=f"🎵 Яндекс Музыка: {token_status}", callback_data="ym:menu")])
    rows.append([InlineKeyboardButton(text="➕ Добавить свой источник", callback_data="src:add")])
    for i, src in enumerate(CUSTOM_SOURCES.get(user_id, [])):
        mark = "🟢" if src.get("enabled", True) else "⚪"
        rows.append([
            InlineKeyboardButton(text=f"{mark} {src['name'][:24]}", callback_data=f"src:custom:{i}"),
            InlineKeyboardButton(text="🗑", callback_data=f"src:del:{i}"),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_text(user_id: int) -> str:
    settings = user_settings(user_id)
    enabled = sum(1 for k in BUILTIN_SOURCES if settings.get(k, True))
    custom = len(CUSTOM_SOURCES.get(user_id, []))
    return (
        "⚙️ <b>НАСТРОЙКИ ПОИСКА</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"Встроенные: <b>{enabled}/{len(BUILTIN_SOURCES)}</b> · Свои: <b>{custom}/5</b>\n\n"
        "<b>Deezer / iTunes</b> — превью 30с, находят почти всё.\n"
        "<b>Free To Use / Jamendo / Archive</b> — полные треки.\n\n"
        f"<b>Яндекс Музыка:</b> {'подключена' if get_yandex_token(user_id) else 'не подключена'} — личный токен расширяет поиск.\n\n"
        "<i>Нажми на источник, чтобы вкл/выкл.</i>"
    )


def parse_track_list(text: str) -> list[tuple[str, str]]:
    result = []
    for raw in (text or "").splitlines():
        line = re.sub(r"^\s*(?:\d+[.)]|[-*•])\s*", "", raw.strip())
        if not line:
            continue
        m = re.match(r"^(.+?)\s+[—–-]\s+(.+?)\s*$", line)
        if m:
            a, t = m.group(1).strip(" \t,;"), m.group(2).strip()
            if a and t:
                result.append((a, t))
        if len(result) >= MAX_TRACKS:
            break
    return result


def selection_key(message: Message, user_id: int):
    return (message.chat.id, user_id)


def render_selection(state: dict):
    items, page, selected = state["items"], state["page"], state["selected"]
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    start = page * PAGE_SIZE
    chunk = items[start:start + PAGE_SIZE]
    lines = [
        "🎧 <b>РЕЗУЛЬТАТЫ ПОИСКА</b>", "━━━━━━━━━━━━━━━━━━",
        f"Найдено: <b>{len(items)} из {state['total']}</b>",
        f"Выбрано: <b>{len(selected)}</b> · Страница <b>{page + 1}/{pages}</b>",
        "", "<i>Нажми на трек, чтобы изменить выбор.</i>", "",
    ]
    keyboard = []
    for item in chunk:
        idx = item["index"]
        mark = "☑️" if idx in selected else "⬜"
        lines.append(f"{mark} <b>{idx + 1}. {html.escape(item['requested_artist'])} — {html.escape(item['requested_title'])}</b>")
        lines.append(
            f"<blockquote>Совпадение: {html.escape(item['candidate']['artist'])} — "
            f"{html.escape(item['candidate']['title'])}\nИсточник: {html.escape(item['candidate']['source'])}</blockquote>")
        keyboard.append([InlineKeyboardButton(
            text=f"{mark} {idx + 1}. {item['requested_title'][:32]}",
            callback_data=f"tog:{state['id']}:{idx}")])
    if not chunk:
        lines.append("Ничего не найдено.")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"pg:{state['id']}:{page - 1}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"pg:{state['id']}:{page + 1}"))
    if nav:
        keyboard.append(nav)
    keyboard.append([
        InlineKeyboardButton(text="Выделить все", callback_data=f"all:{state['id']}"),
        InlineKeyboardButton(text="Снять все", callback_data=f"none:{state['id']}"),
    ])
    keyboard.append([InlineKeyboardButton(
        text=f"⬇️ Скачать выбранное ({len(selected)})", callback_data=f"dl:{state['id']}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


async def update_selection_message(callback: CallbackQuery, state: dict):
    text, markup = render_selection(state)
    await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "🎵 <b>МУЗЫКАЛЬНЫЙ ПОИСК</b>\n━━━━━━━━━━━━━━━━━━\n"
        "Пришли список композиций — найду доступные треки.\n\n"
        "<b>Формат:</b>\n<blockquote><code>Исполнитель — Название</code></blockquote>\n"
        "<b>Лимит:</b> до 300.\n\n"
        "По умолчанию: <b>Deezer</b> + <b>iTunes</b> (превью 30с) — находят почти всё.\n"
        "Полные MP3: Free To Use / Jamendo / Archive.\n\n"
        "⚙️ /settings · ℹ️ /help",
        parse_mode=ParseMode.HTML)


@dp.message(Command("settings"))
async def settings_command(message: Message):
    await message.answer(settings_text(message.from_user.id),
                         reply_markup=settings_keyboard(message.from_user.id), parse_mode=ParseMode.HTML)


@dp.callback_query(F.data.startswith("src:"))
async def source_settings_callback(callback: CallbackQuery):
    user_id = callback.from_user.id
    data = callback.data.split(":")
    if len(data) == 2 and data[1] in BUILTIN_SOURCES:
        s = user_settings(user_id)
        s[data[1]] = not s.get(data[1], True)
        await callback.message.edit_text(settings_text(user_id), reply_markup=settings_keyboard(user_id),
                                         parse_mode=ParseMode.HTML)
        await callback.answer("Сохранено")
        return
    if len(data) == 2 and data[1] == "add":
        ADD_SOURCE_WAIT.add(user_id)
        await callback.answer()
        await callback.message.answer(
            "➕ <b>ДОБАВЛЕНИЕ ИСТОЧНИКА</b>\n━━━━━━━━━━━━━━━━━━\n"
            "Отправь одной строкой:\n"
            "<blockquote><code>Название | https://example.com/search?q={query}</code></blockquote>"
            "Параметры: <code>{query}</code>, <code>{artist}</code>, <code>{title}</code>.\n"
            "Ответ API: JSON с <code>results</code>/<code>data</code>/<code>tracks</code>, "
            "поля <code>artist</code>, <code>title</code>, <code>url</code> (https).",
            parse_mode=ParseMode.HTML)
        return
    if len(data) == 3 and data[1] == "custom":
        try:
            i = int(data[2])
            sources = CUSTOM_SOURCES.get(user_id, [])
            if 0 <= i < len(sources):
                sources[i]["enabled"] = not sources[i].get("enabled", True)
                await callback.message.edit_text(settings_text(user_id), reply_markup=settings_keyboard(user_id),
                                                 parse_mode=ParseMode.HTML)
                await callback.answer("Сохранено")
                return
        except (ValueError, IndexError):
            pass
    if len(data) == 3 and data[1] == "del":
        try:
            i = int(data[2])
            sources = CUSTOM_SOURCES.get(user_id, [])
            if 0 <= i < len(sources):
                removed = sources.pop(i)
                await callback.message.edit_text(settings_text(user_id), reply_markup=settings_keyboard(user_id),
                                                 parse_mode=ParseMode.HTML)
                await callback.answer(f"Удалён: {removed['name'][:40]}")
                return
        except (ValueError, IndexError):
            pass
    await callback.answer("Неизвестная настройка", show_alert=True)


@dp.message(Command("help"))
async def help_command(message: Message):
    await start(message)

@dp.callback_query(F.data.startswith("ym:"))
async def yandex_token_callback(callback: CallbackQuery):
    user_id = callback.from_user.id
    action = callback.data.split(":", 1)[1]
    if callback.message.chat.type != "private":
        await callback.answer("Управление токеном доступно только в личном чате с ботом.", show_alert=True)
        return
    if action == "menu":
        connected = bool(get_yandex_token(user_id))
        rows = [[InlineKeyboardButton(text="🔁 Заменить токен" if connected else "➕ Добавить токен", callback_data="ym:add")]]
        if connected:
            rows.append([InlineKeyboardButton(text="🗑 Удалить токен", callback_data="ym:remove")])
        await callback.message.answer(
            "🎵 <b>ЯНДЕКС МУЗЫКА</b>\n━━━━━━━━━━━━━━━━━━\n"
            + ("🟢 Личный токен сохранён. Он используется только для вашего поиска." if connected else "⚪ Токен не добавлен. Добавьте OAuth-токен Яндекс Музыки.")
            + "\n\n<i>Токен не будет отображаться в сообщениях бота.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=ParseMode.HTML)
        await callback.answer()
    elif action == "add":
        ADD_YANDEX_TOKEN_WAIT.add(user_id)
        await callback.message.answer(
            "🔐 <b>ОТПРАВЬТЕ ТОКЕН</b>\nПришлите OAuth-токен следующим сообщением в этот личный чат. Сообщение с токеном будет удалено.",
            parse_mode=ParseMode.HTML)
        await callback.answer("Ожидаю токен")
    elif action == "remove":
        delete_yandex_token(user_id)
        ADD_YANDEX_TOKEN_WAIT.discard(user_id)
        await callback.message.answer("🗑 Личный токен Яндекс Музыки удалён.")
        await callback.answer("Удалено")


@dp.message(F.text)
async def receive_track_list(message: Message):
    user_id = message.from_user.id
    if user_id in ADD_YANDEX_TOKEN_WAIT:
        ADD_YANDEX_TOKEN_WAIT.discard(user_id)
        supplied = (message.text or "").strip()
        try:
            await message.delete()
        except Exception:
            pass
        if message.chat.type != "private":
            await message.answer("⚠️ Отправьте токен только в личном чате с ботом.")
            return
        if len(supplied) < 20 or len(supplied) > 4096 or any(ch.isspace() for ch in supplied):
            await message.answer("⚠️ Похоже, это не OAuth-токен. Нажмите «Добавить токен» и попробуйте ещё раз.")
            return
        save_yandex_token(user_id, supplied)
        supplied = ""
        await message.answer("✅ Личный токен Яндекс Музыки сохранён. Теперь поиск будет использовать его автоматически.")
        return
    if user_id in ADD_SOURCE_WAIT:
        ADD_SOURCE_WAIT.discard(user_id)
        parts = (message.text or "").split("|", 1)
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            await message.answer("⚠️ Формат: <code>Название | https://...{query}</code>", parse_mode=ParseMode.HTML)
            return
        name, url = parts[0].strip()[:50], parts[1].strip()
        if not url.startswith("https://") or not urllib.parse.urlparse(url).hostname:
            await message.answer("⚠️ Нужен корректный HTTPS-адрес.")
            return
        if not any(t in url for t in ("{query}", "{artist}", "{title}")):
            await message.answer("⚠️ В URL нужен {query}, {artist} или {title}.", parse_mode=ParseMode.HTML)
            return
        sources = CUSTOM_SOURCES.setdefault(user_id, [])
        if len(sources) >= 5:
            await message.answer("⚠️ Максимум 5 своих источников.")
            return
        sources.append({"name": name, "url": url, "enabled": True})
        await message.answer(
            f"✅ Источник <b>{html.escape(name)}</b> добавлен.",
            parse_mode=ParseMode.HTML, reply_markup=settings_keyboard(user_id))
        return

    tracks = parse_track_list(message.text or "")
    if not tracks:
        await message.answer(
            "⚠️ Формат каждой строки:\n<blockquote><code>Исполнитель — Название</code></blockquote>",
            parse_mode=ParseMode.HTML)
        return
    status = await message.answer(
        f"🔎 <b>ПОИСК</b>\nКомпозиций: <b>{len(tracks)}</b>\nDeezer, iTunes и др…",
        parse_mode=ParseMode.HTML)
    found_items, missing = [], []
    for index, (artist, title) in enumerate(tracks):
        candidates, reason = await asyncio.to_thread(find_candidates, artist, title, user_id, user_settings, get_yandex_token(user_id))
        if candidates:
            found_items.append({"index": index, "requested_artist": artist, "requested_title": title,
                                "candidate": candidates[0], "alternatives": candidates[1:]})
        else:
            missing.append((index, artist, title, reason))
        if (index + 1) % 5 == 0 or index + 1 == len(tracks):
            try:
                await status.edit_text(
                    f"🔎 <b>ПОИСК</b>\nПроверено: <b>{index + 1}/{len(tracks)}</b>\nНайдено: <b>{len(found_items)}</b>",
                    parse_mode=ParseMode.HTML)
            except Exception:
                pass
    if not found_items:
        PENDING.pop(selection_key(message, user_id), None)
        lines = ["🔎 <b>ПОИСК ЗАВЕРШЁН</b>", "━━━━━━━━━━━━━━━━━━",
                 f"Найдено: <b>0 из {len(tracks)}</b>", "", "Ничего не найдено.",
                 "<i>Проверь написание или /settings.</i>", "", "<b>Без совпадений:</b>"]
        for i, a, t, reason in missing[:12]:
            lines.append(f"\n{i + 1}. <b>{html.escape(a)} — {html.escape(t)}</b>\n<blockquote>«{html.escape(reason)}»</blockquote>")
        if len(missing) > 12:
            lines.append(f"\n…и ещё {len(missing) - 12}.")
        await status.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return

    state_id = secrets.token_hex(4)
    state = {"id": state_id, "total": len(tracks), "items": found_items,
             "selected": {item["index"] for item in found_items}, "page": 0, "missing": missing, "downloading": False}
    PENDING[selection_key(message, user_id)] = state
    text, markup = render_selection(state)
    if missing:
        preview = "\n".join(
            f"• {i + 1}. {html.escape(a)} — {html.escape(t)} <blockquote>«{html.escape(r)}»</blockquote>"
            for i, a, t, r in missing[:8])
        if len(missing) > 8:
            preview += f"\n…и ещё {len(missing) - 8}."
        text += f"\n\n<b>Не найдено: {len(missing)}</b>\n{preview}"
    try:
        await status.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except Exception:
        await message.answer(text[:4000], reply_markup=markup, parse_mode=ParseMode.HTML)


@dp.callback_query(F.data.startswith(("tog:", "pg:", "all:", "none:", "dl:")))
async def selection_callback(callback: CallbackQuery):
    try:
        action, state_id, *args = callback.data.split(":")
        key = (callback.message.chat.id, callback.from_user.id)
        state = PENDING.get(key)
        if not state or state.get("id") != state_id:
            await callback.answer("Сессия устарела. Отправь список заново.", show_alert=True)
            return
        if action == "tog":
            idx = int(args[0])
            if idx in state["selected"]:
                state["selected"].discard(idx)
            else:
                state["selected"].add(idx)
            await update_selection_message(callback, state)
            await callback.answer()
        elif action == "pg":
            state["page"] = int(args[0])
            await update_selection_message(callback, state)
            await callback.answer()
        elif action == "all":
            state["selected"] = {item["index"] for item in state["items"]}
            await update_selection_message(callback, state)
            await callback.answer("Выбрано всё")
        elif action == "none":
            state["selected"] = set()
            await update_selection_message(callback, state)
            await callback.answer("Снято всё")
        elif action == "dl":
            if state.get("downloading"):
                await callback.answer("Уже скачиваю…")
                return
            chosen = [item for item in state["items"] if item["index"] in state["selected"]]
            if not chosen:
                await callback.answer("Ничего не выбрано", show_alert=True)
                return
            state["downloading"] = True
            await callback.message.edit_text(
                f"⬇️ <b>СКАЧИВАНИЕ</b>\nОтправляю <b>{len(chosen)}</b>…", parse_mode=ParseMode.HTML)
            sent, failed = 0, []
            for item in chosen:
                try:
                    data, filename, source = await asyncio.to_thread(
                        download_candidate, item["candidate"], item["requested_title"], get_yandex_token(callback.from_user.id))
                    candidate = item["candidate"]
                    cover_data = await asyncio.to_thread(download_cover, candidate)
                    performer = candidate.get("artist") or item["requested_artist"]
                    track_title = candidate.get("title") or item["requested_title"]
                    send_args = {
                        "chat_id": callback.message.chat.id,
                        "audio": BufferedInputFile(data, filename=filename),
                        "title": track_title,
                        "performer": performer,
                        "caption": f"{performer} — {track_title}\nИсточник: {source}"[:1024],
                    }
                    if cover_data:
                        send_args["thumbnail"] = BufferedInputFile(cover_data, filename="cover.jpg")
                    try:
                        await bot.send_audio(**send_args)
                    except Exception:
                        if not cover_data:
                            raise
                        log.warning("Audio thumbnail rejected by Telegram; retrying without cover")
                        send_args.pop("thumbnail", None)
                        await bot.send_audio(**send_args)
                    sent += 1
                except Exception:
                    log.exception("Download failed")
                    failed.append((item["requested_artist"], item["requested_title"], "Аудио недоступно"))
            result = f"✅ <b>ГОТОВО</b>\n━━━━━━━━━━━━━━━━━━\nОтправлено: <b>{sent} из {len(chosen)}</b>"
            if failed:
                result += f"\n\n⚠️ Не удалось: <b>{len(failed)}</b>"
                for a, t, r in failed[:15]:
                    result += f"\n{html.escape(a)} — {html.escape(t)}\n<blockquote>«{html.escape(r)}»</blockquote>"
            await callback.message.edit_text(result, parse_mode=ParseMode.HTML)
            PENDING.pop(key, None)
            await callback.answer("Готово")
    except Exception:
        log.exception("Selection callback failed")
        await callback.answer("Ошибка. Попробуй ещё раз.", show_alert=True)


async def health(request: web.Request):
    return web.json_response({"status": "ok", "version": "5.0"})


async def on_startup(app: web.Application):
    if not RENDER_EXTERNAL_URL:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing.")
    webhook_url = RENDER_EXTERNAL_URL + WEBHOOK_PATH
    await bot.set_webhook(url=webhook_url, secret_token=WEBHOOK_SECRET,
                          allowed_updates=dp.resolve_used_update_types())
    log.info("Webhook: %s", webhook_url)


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET,
                         handle_in_background=True).register(app, path=WEBHOOK_PATH)
    app.on_startup.append(on_startup)
    return app


if __name__ == "__main__":
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    web.run_app(create_app(), host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
