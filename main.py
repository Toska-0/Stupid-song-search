import asyncio
import logging
import os
import re
import json
import urllib.request
from types import SimpleNamespace
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
from yandex_music import Client

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
YM_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "").strip()
PAGE_SIZE = 8
MAX_TRACKS = 300

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ymbot")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Add it in Railway Variables.")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

@dataclass
class PlaylistSession:
    tracks: list = field(default_factory=list)
    selected: set = field(default_factory=set)
    title: str = "Плейлист"
    page: int = 0

sessions: dict[int, PlaylistSession] = {}

def playlist_id_from_url(value: str) -> str | None:
    match = re.search(r"music\.yandex\.(?:ru|com|by|kz|uz)/playlists/([a-zA-Z0-9_-]+)", value)
    return match.group(1) if match else None

def load_playlist_sync(playlist_id: str):
    errors = []
    # Public share UUID endpoint in the current Yandex Music API.
    for host in ("https://api.music.yandex.ru", "https://api.music.yandex.net"):
        url = f"{host}/playlist/{playlist_id}?richTracks=true"
        request = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
            "x-yandex-music-without-invocation-info": "1",
        })
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                payload = json.loads(response.read().decode("utf-8"))
            data = payload.get("result", payload)
            tracks = []
            for item in data.get("tracks") or []:
                raw = item.get("track", item) if isinstance(item, dict) else {}
                artists = [SimpleNamespace(name=x.get("name", "Неизвестный исполнитель"))
                           for x in raw.get("artists", []) if isinstance(x, dict)]
                tracks.append(SimpleNamespace(title=raw.get("title", "Без названия"),
                                               artists=artists, id=raw.get("id")))
            if tracks:
                return SimpleNamespace(title=data.get("title") or "Плейлист Яндекс Музыки"), tracks
            errors.append(f"{host}: empty track list")
        except Exception as exc:
            errors.append(f"{host}: {type(exc).__name__}: {exc}")
    raise RuntimeError("Yandex public playlist API failed: " + " | ".join(errors))

def track_label(track) -> str:
    artists = ", ".join(a.name for a in (getattr(track, "artists", None) or [])) or "Неизвестный исполнитель"
    title = getattr(track, "title", None) or "Без названия"
    return f"{artists} — {title}"

def make_keyboard(user_id: int):
    session = sessions[user_id]
    kb = InlineKeyboardBuilder()
    start = session.page * PAGE_SIZE
    for i, track in enumerate(session.tracks[start:start + PAGE_SIZE], start=start):
        mark = "☑️" if i in session.selected else "▫️"
        kb.button(text=f"{mark} {track_label(track)[:48]}", callback_data=f"toggle:{i}")
    kb.adjust(1)
    if session.page > 0:
        kb.button(text="⬅️", callback_data=f"page:{session.page - 1}")
    if start + PAGE_SIZE < len(session.tracks):
        kb.button(text="➡️", callback_data=f"page:{session.page + 1}")
    kb.button(text="Выбрать все", callback_data="all")
    kb.button(text="Снять выбор", callback_data="none")
    kb.button(text=f"Получить выбранные ({len(session.selected)})", callback_data="download")
    kb.adjust(1)
    return kb.as_markup()

@dp.message(CommandStart())
async def start(message: Message):
    await message.answer("Привет! Отправь ссылку на публичный плейлист Яндекс Музыки. Я загружу список композиций, и ты сможешь выбрать нужные треки.")

@dp.message(F.text)
async def playlist_message(message: Message):
    playlist_id = playlist_id_from_url(message.text or "")
    if not playlist_id:
        await message.answer("Не вижу ссылку на плейлист. Пришли ссылку вида music.yandex.ru/playlists/...")
        return
    status = await message.answer("⏳ Загружаю список композиций…")
    try:
        playlist, tracks = await asyncio.to_thread(load_playlist_sync, playlist_id)
        tracks = tracks[:MAX_TRACKS]
        if not tracks:
            await status.edit_text("В плейлисте не нашлось доступных композиций.")
            return
        title = getattr(playlist, "title", None) or "Плейлист Яндекс Музыки"
        sessions[message.from_user.id] = PlaylistSession(tracks=tracks, title=title)
        await status.edit_text(
            f"🎵 <b>{title}</b>\nКомпозиции: {len(tracks)}\nВыбери треки кнопками ниже:",
            reply_markup=make_keyboard(message.from_user.id),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.exception("Playlist loading failed")
        await status.edit_text(f"Не удалось прочитать плейлист: {type(exc).__name__}. Проверь, что плейлист доступен.")

@dp.callback_query(F.data.startswith("toggle:"))
async def toggle_track(call: CallbackQuery):
    session = sessions.get(call.from_user.id)
    if not session:
        await call.answer("Сессия устарела. Отправь ссылку ещё раз.", show_alert=True)
        return
    index = int(call.data.split(":")[1])
    if index in session.selected:
        session.selected.remove(index)
    else:
        session.selected.add(index)
    await call.message.edit_reply_markup(reply_markup=make_keyboard(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data.startswith("page:"))
async def change_page(call: CallbackQuery):
    session = sessions.get(call.from_user.id)
    if not session:
        await call.answer("Сессия устарела.", show_alert=True)
        return
    session.page = max(0, int(call.data.split(":")[1]))
    await call.message.edit_reply_markup(reply_markup=make_keyboard(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data.in_({"all", "none"}))
async def select_tracks(call: CallbackQuery):
    session = sessions.get(call.from_user.id)
    if not session:
        await call.answer("Сессия устарела.", show_alert=True)
        return
    session.selected = set(range(len(session.tracks))) if call.data == "all" else set()
    await call.message.edit_reply_markup(reply_markup=make_keyboard(call.from_user.id))
    await call.answer("Готово")

@dp.callback_query(F.data == "download")
async def selected_tracks(call: CallbackQuery):
    session = sessions.get(call.from_user.id)
    if not session:
        await call.answer("Сессия устарела.", show_alert=True)
        return
    if not session.selected:
        await call.answer("Сначала выбери хотя бы один трек.", show_alert=True)
        return
    chosen = [track_label(session.tracks[i]) for i in sorted(session.selected)]
    text = "Выбрано композиций: " + str(len(chosen)) + "\n\n" + "\n".join(f"• {name}" for name in chosen[:50])
    text += "\n\nСписок выбранных треков готов. Для отправки MP3 потребуется отдельный разрешённый источник аудиофайлов. Бот не обходит DRM и ограничения подписки Яндекс Музыки."
    await call.message.answer(text)
    await call.answer("Список выбранных треков готов")

async def main():
    log.info("Bot started; polling")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
