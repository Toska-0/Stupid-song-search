import asyncio
import logging
import os
import re
import json
import urllib.request
import urllib.parse
from types import SimpleNamespace
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, BufferedInputFile
from difflib import SequenceMatcher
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
    from urllib.parse import urlparse, unquote
    candidate = (value or "").strip()
    match = re.search(r"https?://[^\s<>]+", candidate)
    if match:
        candidate = match.group(0).rstrip(").,!?]}")
    parsed = urlparse(candidate if "://" in candidate else "https://" + candidate)
    host = (parsed.hostname or "").lower()
    if host not in {"music.yandex.ru", "music.yandex.com", "music.yandex.by", "music.yandex.kz", "music.yandex.uz"}:
        return None
    path = unquote(parsed.path).strip("/")
    old = re.fullmatch(r"users/([^/]+)/playlists/(\d+)", path)
    if old:
        return "users/%s/playlists/%s" % (old.group(1), old.group(2))
    new = re.fullmatch(r"playlists/((?:lk\.)?[0-9a-fA-F-]{36})", path)
    if new:
        return new.group(1)
    return None
def load_playlist_sync(playlist_id: str):
    # Same working API flow as music_playlists.plugin.
    headers = {
        "User-Agent": "Yandex-Music-API",
        "X-Yandex-Music-Client": "YandexMusicAndroid/24023621",
        "Accept-Language": "ru,en;q=0.8",
    }
    url = ("https://api.music.yandex.net/" + playlist_id if playlist_id.startswith("users/")
           else "https://api.music.yandex.net/playlist/" + playlist_id)

    def request_json(request_url, data=None):
        request = urllib.request.Request(request_url, headers=headers, data=data)
        with urllib.request.urlopen(request, timeout=25) as response:
            return json.loads(response.read().decode("utf-8"))

    payload = request_json(url)
    if payload.get("error"):
        raise RuntimeError("Yandex API: " + str(payload["error"]))
    data = payload.get("result")
    if not isinstance(data, dict):
        raise RuntimeError("Yandex API вернул неожиданный ответ: отсутствует result")

    items = data.get("tracks") or []
    by_id, missing = {}, []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw = item.get("track")
        track_id = str(item.get("id") or (raw or {}).get("id") or "")
        if raw:
            by_id[track_id] = raw
        elif track_id:
            album_id = item.get("albumId")
            missing.append(track_id + (":" + str(album_id) if album_id else ""))

    for offset in range(0, len(missing), 100):
        chunk = missing[offset:offset + 100]
        body = urllib.parse.urlencode({"track-ids": ",".join(chunk)}).encode()
        extra = request_json("https://api.music.yandex.net/tracks", data=body)
        for raw in extra.get("result") or []:
            by_id[str(raw.get("id"))] = raw

    tracks = []
    for item in items:
        if not isinstance(item, dict):
            continue
        track_id = str(item.get("id") or (item.get("track") or {}).get("id") or "")
        raw = by_id.get(track_id)
        if not raw:
            continue
        artists = [SimpleNamespace(name=x.get("name", "Неизвестный исполнитель"))
                   for x in raw.get("artists", []) if isinstance(x, dict)]
        tracks.append(SimpleNamespace(title=raw.get("title", "Без названия"),
                                      artists=artists, id=raw.get("id")))
    if not tracks:
        raise RuntimeError("API Яндекс Музыки ответил, но список треков пустой")
    return SimpleNamespace(title=data.get("title") or "Плейлист Яндекс Музыки"), tracks


def parse_track_list(text: str):
    parsed = []
    for line in (text or "").splitlines():
        line = line.strip().lstrip("•*- ").strip()
        if not line:
            continue
        line = re.sub(r"^\\d+[.)]\\s*", "", line)
        match = re.match(r"^(.+?)\\s+[—–-]\\s+(.+?)$", line)
        if match:
            artist, title = match.group(1).strip(), match.group(2).strip()
            if artist and title:
                parsed.append((artist, title))
    return parsed[:50]


def _norm(value: str) -> str:
    value = (value or "").lower().replace("&", " and ")
    value = re.sub(r"[\\W_]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def _ia_json(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "ToskaYandexMusicBot/1.0"})
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.loads(response.read().decode("utf-8"))


def find_legal_audio_sync(artist: str, title: str):
    # Only use Internet Archive items with explicit CC/Public Domain metadata.
    query = 'mediatype:audio AND title:"%s"' % title.replace('"', "\\\"")
    search_url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode({
        "q": query, "fl[]": ["identifier", "title", "creator"],
        "rows": 20, "page": 1, "output": "json",
    }, doseq=True)
    docs = (_ia_json(search_url).get("response") or {}).get("docs") or []
    wanted_title = _norm(title)
    wanted_artists = [_norm(x) for x in artist.split(",") if _norm(x)]
    candidates = []
    for doc in docs:
        actual_title = _norm(doc.get("title", ""))
        actual_artist = _norm(doc.get("creator", ""))
        ts = SequenceMatcher(None, wanted_title, actual_title).ratio()
        ars = max([SequenceMatcher(None, x, actual_artist).ratio() for x in wanted_artists] or [0])
        if any(x and x in actual_artist for x in wanted_artists):
            ars = max(ars, 0.95)
        if ts >= 0.82 and ars >= 0.55:
            candidates.append((ts * 0.7 + ars * 0.3, doc))
    candidates.sort(key=lambda x: x[0], reverse=True)

    for _, doc in candidates[:8]:
        identifier = doc.get("identifier")
        if not identifier:
            continue
        try:
            metadata = _ia_json("https://archive.org/metadata/" + urllib.parse.quote(identifier, safe=""))
            meta = metadata.get("metadata") or {}
            license_url = str(meta.get("licenseurl") or "").lower()
            if not ("creativecommons.org/licenses/" in license_url
                    or "creativecommons.org/publicdomain/" in license_url):
                continue
            files = []
            for item in metadata.get("files") or []:
                name = str(item.get("name") or "")
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                size = int(item.get("size") or 0)
                if ext in {"mp3", "ogg", "m4a", "flac"} and 0 < size <= 48 * 1024 * 1024:
                    files.append((0 if ext == "mp3" else 1, name))
            files.sort()
            for _, name in files:
                url = "https://archive.org/download/%s/%s" % (
                    urllib.parse.quote(identifier, safe=""),
                    urllib.parse.quote(name, safe="/"),
                )
                try:
                    request = urllib.request.Request(url, headers={"User-Agent": "ToskaYandexMusicBot/1.0"})
                    with urllib.request.urlopen(request, timeout=45) as response:
                        data = response.read(48 * 1024 * 1024 + 1)
                    if 0 < len(data) <= 48 * 1024 * 1024:
                        filename = re.sub(r"[^A-Za-z0-9._-]+", "_", name.rsplit("/", 1)[-1]) or "track.mp3"
                        return data, filename, license_url
                except Exception:
                    log.exception("Archive file download failed")
        except Exception:
            log.exception("Archive metadata lookup failed: %s", identifier)
    return None


async def deliver_track_list(message: Message, tracks):
    status = await message.answer(
        "🔎 Получил %d трек(ов). Ищу совпадения в источниках с явно указанной "
        "лицензией Creative Commons / Public Domain…" % len(tracks)
    )
    sent, missing = [], []
    for artist, title in tracks:
        try:
            result = await asyncio.to_thread(find_legal_audio_sync, artist, title)
            if result is None:
                missing.append("%s — %s" % (artist, title))
            else:
                data, filename, license_url = result
                caption = "%s — %s\\nИсточник: Internet Archive\\nЛицензия: %s" % (
                    artist, title, license_url
                )
                await message.answer_audio(
                    audio=BufferedInputFile(data, filename=filename),
                    caption=caption[:1024],
                )
                sent.append("%s — %s" % (artist, title))
        except Exception:
            log.exception("Track search/send failed: %s — %s", artist, title)
            missing.append("%s — %s" % (artist, title))
        await asyncio.sleep(0.35)

    report = ["📦 Поиск завершён. Отправлено: %d из %d." % (len(sent), len(tracks))]
    if missing:
        report.append("\\nНе найдено в разрешённых источниках (%d):" % len(missing))
        report.extend("• " + item for item in missing[:35])
        if len(missing) > 35:
            report.append("…и ещё %d" % (len(missing) - 35))
    await status.edit_text("\\n".join(report))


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
    text = message.text or ""
    playlist_id = playlist_id_from_url(text)
    if not playlist_id:
        tracks = parse_track_list(text)
        if tracks:
            await deliver_track_list(message, tracks)
        else:
            await message.answer(
                "Не распознал список. Формат строк:\\n"
                "Исполнитель, Исполнитель — Название трека\\n\\n"
                "Или отправь ссылку на публичный плейлист Яндекс Музыки."
            )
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
            f"🎵 <b>{title}</b>\\nКомпозиции: {len(tracks)}\\nВыбери треки кнопками ниже:",
            reply_markup=make_keyboard(message.from_user.id),
            parse_mode="HTML",
        )
    except Exception as exc:
        log.exception("Playlist loading failed")
        await status.edit_text(f"Не удалось прочитать плейлист: {type(exc).__name__}: {str(exc)[:700]}")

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
        await call.answer("Сессия устарела. Отправь ссылку ещё раз.", show_alert=True)
        return
    if not session.selected:
        await call.answer("Сначала выбери хотя бы один трек.", show_alert=True)
        return
    chosen = []
    for i in sorted(session.selected):
        track = session.tracks[i]
        artists = ", ".join(a.name for a in (getattr(track, "artists", None) or [])) or "Неизвестный исполнитель"
        title = getattr(track, "title", None) or "Без названия"
        chosen.append((artists, title))
    await call.answer("Начинаю поиск аудио")
    await deliver_track_list(call.message, chosen)

async def main():
    log.info("Bot started; polling")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
