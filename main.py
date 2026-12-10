import asyncio
import hashlib
import html
import json
import logging
import os
import re
import urllib.parse
import urllib.request
from difflib import SequenceMatcher

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, BufferedInputFile
from aiogram.enums import ParseMode
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAX_TRACKS = 300
MAX_AUDIO_SIZE = 48 * 1024 * 1024
SEARCH_TIMEOUT = 20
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


def parse_track_list(text: str) -> list[tuple[str, str]]:
    result = []
    for raw_line in (text or "").splitlines():
        line = re.sub(r"^\s*(?:\d+[.)]|[-*•])\s*", "", raw_line.strip())
        if not line:
            continue
        match = re.match(r"^(.+?)\s+[—–-]\s+(.+?)\s*$", line)
        if match:
            artist, title = match.group(1).strip(" \t,;"), match.group(2).strip()
            if artist and title:
                result.append((artist, title))
        if len(result) >= MAX_TRACKS:
            break
    return result


def normalize(value: str) -> str:
    value = (value or "").lower().replace("&", " and ")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def request_bytes(url: str, timeout: int = SEARCH_TIMEOUT, max_bytes: int = 2_000_000) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "ToskaTrackListBot/3.0"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Ответ источника слишком большой")
    return data


def request_json(url: str) -> dict:
    return json.loads(request_bytes(url).decode("utf-8"))


def score_match(artist: str, title: str, found_artist: str, found_title: str) -> float:
    wanted_title, actual_title = normalize(title), normalize(found_title)
    wanted_artist, actual_artist = normalize(artist), normalize(found_artist)
    title_score = SequenceMatcher(None, wanted_title, actual_title).ratio()
    artist_score = SequenceMatcher(None, wanted_artist, actual_artist).ratio()
    if wanted_artist and wanted_artist in actual_artist:
        artist_score = max(artist_score, 0.96)
    return title_score * 0.65 + artist_score * 0.35


def download_mp3(url: str, source: str, title: str) -> tuple[bytes, str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "ToskaTrackListBot/3.0"})
    with urllib.request.urlopen(req, timeout=45) as response:
        content_type = response.headers.get("Content-Type", "").lower()
        final_url = response.geturl()
        data = response.read(MAX_AUDIO_SIZE + 1)
    if not data:
        raise ValueError("Источник вернул пустой файл")
    if len(data) > MAX_AUDIO_SIZE:
        raise ValueError("MP3 превышает лимит Telegram-бота (48 МБ)")
    # All selected provider endpoints explicitly request/return MP3.
    if "text/html" in content_type or data[:15].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("Вместо аудио источник вернул HTML-страницу")
    has_mp3_header = data[:3] == b"ID3" or any(
        data[pos] == 0xFF and (data[pos + 1] & 0xE0) == 0xE0
        for pos in range(min(len(data) - 1, 4096))
    )
    if not has_mp3_header:
        raise ValueError("Скачанный файл не похож на MP3")
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", title).strip("._") or "track"
    if not filename.lower().endswith(".mp3"):
        filename += ".mp3"
    return data, filename, source


def search_freetouse(artist: str, title: str):
    query = urllib.parse.urlencode({"query": f"{artist} {title}", "limit": 30, "order": "downloads", "sort": "desc"})
    payload = request_json("https://api.freetouse.com/v3/music/tracks/search?" + query)
    tracks = payload.get("data") or []
    candidates = []
    for track in tracks:
        artists = track.get("artists") or []
        artist_names = []
        for entry in artists:
            if isinstance(entry, list) and len(entry) > 1 and isinstance(entry[1], dict):
                artist_names.append(str(entry[1].get("name") or ""))
        found_artist = ", ".join(artist_names)
        found_title = str(track.get("title") or "")
        score = score_match(artist, title, found_artist, found_title)
        if score >= 0.72:
            mp3_url = ((track.get("files") or {}).get("mp3") or "").strip()
            if mp3_url:
                candidates.append((score, mp3_url))
    candidates.sort(reverse=True)
    if not candidates:
        return None, "Free To Use: совпадений с доступным MP3 не найдено"
    last_error = "Free To Use: MP3 недоступен"
    for _, url in candidates[:5]:
        try:
            return download_mp3(url, "Free To Use", title), None
        except Exception as exc:
            last_error = f"Free To Use: найден трек, но MP3 недоступен ({type(exc).__name__}: {exc})"
    return None, last_error


def search_jamendo(artist: str, title: str):
    if not JAMENDO_CLIENT_ID:
        return None, "Jamendo: не настроен JAMENDO_CLIENT_ID"
    params = {
        "client_id": JAMENDO_CLIENT_ID,
        "format": "json",
        "namesearch": title,
        "artist_name": artist,
        "limit": 30,
        "order": "relevance",
        "audiodlformat": "mp32",
        "include": "musicinfo",
    }
    payload = request_json("https://api.jamendo.com/v3.0/tracks/?" + urllib.parse.urlencode(params))
    tracks = payload.get("results") or []
    candidates = []
    for track in tracks:
        found_artist = str(track.get("artist_name") or "")
        found_title = str(track.get("name") or "")
        score = score_match(artist, title, found_artist, found_title)
        if score >= 0.72 and track.get("audiodownload_allowed") is True:
            candidates.append((score, str(track.get("id") or "")))
    candidates.sort(reverse=True)
    if not candidates:
        return None, "Jamendo: совпадение не найдено или автор запретил скачивание"
    last_error = "Jamendo: файл не удалось скачать"
    for _, track_id in candidates[:5]:
        if not track_id:
            continue
        url = "https://api.jamendo.com/v3.0/tracks/file/?" + urllib.parse.urlencode({
            "client_id": JAMENDO_CLIENT_ID, "id": track_id, "audioformat": "mp32", "action": "download"
        })
        try:
            return download_mp3(url, "Jamendo", title), None
        except Exception as exc:
            last_error = f"Jamendo: MP3 недоступен ({type(exc).__name__}: {exc})"
    return None, last_error


def search_archive(artist: str, title: str):
    query = f'mediatype:audio AND title:"{title.replace(chr(34), "")}"'
    params = urllib.parse.urlencode({
        "q": query, "fl[]": ["identifier", "title", "creator"], "rows": 30, "page": 1, "output": "json"
    }, doseq=True)
    docs = (request_json("https://archive.org/advancedsearch.php?" + params).get("response") or {}).get("docs") or []
    candidates = []
    for doc in docs:
        creator = doc.get("creator", "")
        found_artist = ", ".join(map(str, creator)) if isinstance(creator, list) else str(creator)
        found_title = str(doc.get("title") or "")
        score = score_match(artist, title, found_artist, found_title)
        if score >= 0.72 and doc.get("identifier"):
            candidates.append((score, doc["identifier"]))
    candidates.sort(reverse=True)
    if not candidates:
        return None, "Internet Archive: совпадение по исполнителю и названию не найдено"
    last_error = "Internet Archive: нет доступного MP3 с разрешённой лицензией"
    for _, identifier in candidates[:5]:
        try:
            metadata = request_json("https://archive.org/metadata/" + urllib.parse.quote(str(identifier), safe=""))
            meta = metadata.get("metadata") or {}
            license_url = str(meta.get("licenseurl") or "")
            lic = license_url.lower()
            if not ("creativecommons.org/licenses/" in lic or "creativecommons.org/publicdomain/" in lic):
                continue
            mp3s = []
            for item in metadata.get("files") or []:
                name = str(item.get("name") or "")
                size = int(item.get("size") or 0) if str(item.get("size") or "").isdigit() else 0
                if name.lower().endswith(".mp3") and 0 < size <= MAX_AUDIO_SIZE:
                    mp3s.append(name)
            for name in mp3s:
                url = "https://archive.org/download/" + urllib.parse.quote(str(identifier), safe="") + "/" + urllib.parse.quote(name, safe="/")
                try:
                    result = download_mp3(url, "Internet Archive", title)
                    return (result[0], result[1], result[2] + " | " + license_url), None
                except Exception as exc:
                    last_error = f"Internet Archive: MP3 найден, но не скачался ({type(exc).__name__}: {exc})"
        except Exception as exc:
            last_error = f"Internet Archive: ошибка метаданных ({type(exc).__name__}: {exc})"
    return None, last_error


def short_reason(reason: str) -> str:
    value = (reason or "").lower()
    if "не настроен" in value or "client_id" in value:
        return "Нужен ключ Jamendo"
    if "не найден" in value or "совпад" in value or "нет результата" in value:
        return "Совпадение не найдено"
    if "запретил скачивание" in value or "разреш" in value or "лиценз" in value:
        return "Скачивание недоступно по лицензии"
    if "mp3 недоступен" in value or "не удалось скачать" in value or "не скачался" in value:
        return "MP3 недоступен"
    if "html" in value or "не похож на mp3" in value:
        return "Источник вернул не MP3"
    if "48 мб" in value or "слишком большой" in value:
        return "Файл слишком большой"
    if "urlerror" in value or "timeouterror" in value or "httperror" in value:
        return "Источник временно недоступен"
    if "ошибка сервиса" in value or "ошибка метаданных" in value:
        return "Ошибка источника"
    return "Нет доступного MP3"


def find_audio(artist: str, title: str):
    errors = []
    # Search several independent catalogs; only download files explicitly exposed by the providers.
    for searcher in (search_freetouse, search_jamendo, search_archive):
        source = searcher.__name__.replace("search_", "").replace("_", " ").title()
        try:
            result, error = searcher(artist, title)
            if result:
                return result, None
            if error:
                errors.append(error)
        except Exception as exc:
            log.exception("%s search failed for %s — %s", source, artist, title)
            errors.append(f"{source}: ошибка сервиса ({type(exc).__name__}: {exc})")
    return None, " | ".join(errors) if errors else "Ни один источник не вернул результат"


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Привет! Отправь список треков текстом: Исполнитель — Название.\n"
        "Обрабатываю до 300 треков. Ищу MP3 в Free To Use, Jamendo и Internet Archive. "
        "Отправляю только файлы, доступные для скачивания у источника."
    )


@dp.message(Command("help"))
async def help_command(message: Message):
    await start(message)


@dp.message(F.text)
async def receive_track_list(message: Message):
    tracks = parse_track_list(message.text or "")
    if not tracks:
        await message.answer("Не распознал список. Формат строки: Исполнитель — Название трека")
        return
    status = await message.answer(
        f"📃 Принято: {len(tracks)}. Ищу MP3 в нескольких каталогах и проверяю скачивание…"
    )
    sent = 0
    failed = []
    for index, (artist, title) in enumerate(tracks, start=1):
        try:
            result, reason = await asyncio.to_thread(find_audio, artist, title)
            if result:
                data, filename, source = result
                await message.answer_audio(
                    audio=BufferedInputFile(data, filename=filename),
                    caption=f"{artist} — {title}\nИсточник: {source}"[:1024],
                )
                sent += 1
            else:
                failed.append((f"{index}. {html.escape(artist)} — {html.escape(title)}", short_reason(reason)))
        except Exception as exc:
            log.exception("Track processing failed: %s — %s", artist, title)
            failed.append((f"{index}. {html.escape(artist)} — {html.escape(title)}", "Ошибка отправки в Telegram"))
        if index % 5 == 0:
            try:
                await status.edit_text(f"🔎 Обработано {index}/{len(tracks)}. Отправлено MP3: {sent}.")
            except Exception:
                pass
    report = [f"Готово. Отправлено MP3: {sent} из {len(tracks)}."]
    await status.edit_text(report[0])
    if failed:
        log.warning("Failed tracks (%s): %s", len(failed), failed)
        header = f"Не отправлено: {len(failed)}. Причины:"
        chunk = header
        for track_line, reason_text in failed:
            item = f"{track_line}\n<blockquote>«{html.escape(reason_text)}»</blockquote>"
            part = "\n\n" + item
            if len(chunk) + len(part) > 3500:
                await message.answer(chunk, parse_mode=ParseMode.HTML)
                chunk = item
            else:
                chunk += part
        if chunk:
            await message.answer(chunk, parse_mode=ParseMode.HTML)


async def health(request: web.Request):
    return web.json_response({"status": "ok"})


async def on_startup(app: web.Application):
    if not RENDER_EXTERNAL_URL:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing. Deploy this app as a Render Web Service.")
    webhook_url = RENDER_EXTERNAL_URL + WEBHOOK_PATH
    await bot.set_webhook(url=webhook_url, secret_token=WEBHOOK_SECRET, allowed_updates=dp.resolve_used_update_types())
    log.info("Webhook configured: %s", webhook_url)


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET, handle_in_background=True).register(app, path=WEBHOOK_PATH)
    app.on_startup.append(on_startup)
    return app


if __name__ == "__main__":
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    log.info("Starting Telegram bot webhook server")
    web.run_app(create_app(), host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
