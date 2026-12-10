import asyncio
import hashlib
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
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MAX_TRACKS = 30
MAX_AUDIO_SIZE = 48 * 1024 * 1024
SEARCH_TIMEOUT = 20
WEBHOOK_PATH = "/telegram/webhook"
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode("utf-8")).hexdigest()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("track-list-bot")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Set it in the hosting environment.")

bot = Bot(BOT_TOKEN)
dp = Dispatcher()


def parse_track_list(text: str) -> list[tuple[str, str]]:
    """Parse lines formatted as 'Artist, Artist — Track title'."""
    result = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^\s*(?:\d+[.)]|[-*•])\s*", "", line)
        # Accept em dash, en dash and a regular hyphen surrounded by spaces.
        match = re.match(r"^(.+?)\s+[—–-]\s+(.+?)\s*$", line)
        if not match:
            continue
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


def archive_json(url: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "ToskaTrackListBot/2.0"},
    )
    with urllib.request.urlopen(request, timeout=SEARCH_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def find_licensed_audio(artist: str, title: str):
    """Return only audio whose Internet Archive metadata declares CC or public domain."""
    query = 'mediatype:audio AND title:"%s"' % title.replace('"', "")
    search_url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode({
        "q": query,
        "fl[]": ["identifier", "title", "creator"],
        "rows": 30,
        "page": 1,
        "output": "json",
    }, doseq=True)

    docs = (archive_json(search_url).get("response") or {}).get("docs") or []
    wanted_title = normalize(title)
    wanted_artists = [normalize(part) for part in artist.split(",") if normalize(part)]
    candidates = []

    for doc in docs:
        actual_title = normalize(str(doc.get("title", "")))
        creator = doc.get("creator", "")
        if isinstance(creator, list):
            actual_artist = normalize(" ".join(map(str, creator)))
        else:
            actual_artist = normalize(str(creator))
        title_score = SequenceMatcher(None, wanted_title, actual_title).ratio()
        artist_score = max(
            [SequenceMatcher(None, part, actual_artist).ratio() for part in wanted_artists] or [0]
        )
        if any(part and part in actual_artist for part in wanted_artists):
            artist_score = max(artist_score, 0.95)
        if title_score >= 0.84 and artist_score >= 0.55:
            candidates.append((title_score * 0.7 + artist_score * 0.3, doc))

    candidates.sort(key=lambda item: item[0], reverse=True)

    for _, doc in candidates[:6]:
        identifier = doc.get("identifier")
        if not identifier:
            continue
        try:
            metadata = archive_json(
                "https://archive.org/metadata/" + urllib.parse.quote(str(identifier), safe="")
            )
            meta = metadata.get("metadata") or {}
            license_url = str(meta.get("licenseurl") or "")
            license_lower = license_url.lower()
            if not (
                "creativecommons.org/licenses/" in license_lower
                or "creativecommons.org/publicdomain/" in license_lower
            ):
                continue

            files = []
            for item in metadata.get("files") or []:
                name = str(item.get("name") or "")
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                try:
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError):
                    continue
                if ext in {"mp3", "ogg", "m4a", "flac"} and 0 < size <= MAX_AUDIO_SIZE:
                    files.append((0 if ext == "mp3" else 1, name))
            files.sort()

            for _, name in files:
                url = "https://archive.org/download/%s/%s" % (
                    urllib.parse.quote(str(identifier), safe=""),
                    urllib.parse.quote(name, safe="/"),
                )
                request = urllib.request.Request(
                    url,
                    headers={"User-Agent": "ToskaTrackListBot/2.0"},
                )
                try:
                    with urllib.request.urlopen(request, timeout=45) as response:
                        data = response.read(MAX_AUDIO_SIZE + 1)
                    if 0 < len(data) <= MAX_AUDIO_SIZE:
                        filename = re.sub(
                            r"[^A-Za-z0-9._-]+", "_", name.rsplit("/", 1)[-1]
                        ) or "audio.mp3"
                        return data, filename, license_url
                except Exception:
                    log.exception("Audio download failed for %s", identifier)
        except Exception:
            log.exception("Archive metadata request failed for %s", identifier)
    return None


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "Привет! Отправь список треков обычным текстом.\n\n"
        "Формат каждой строки:\n"
        "Исполнитель, Исполнитель — Название трека\n\n"
        "Я попробую найти аудио в Internet Archive и отправлю найденные файлы. "
        "Используются только записи с явно указанной лицензией Creative Commons "
        "или Public Domain. Ссылки на плейлисты больше не нужны."
    )


@dp.message(Command("help"))
async def help_command(message: Message):
    await start(message)


@dp.message(F.text)
async def receive_track_list(message: Message):
    text = message.text or ""
    tracks = parse_track_list(text)
    if not tracks:
        await message.answer(
            "Не распознал список треков. Отправь текст, где каждая строка выглядит так:\n"
            "Artist, Artist — Track title"
        )
        return

    status = await message.answer(
        f"📃 Принято треков: {len(tracks)}. Начинаю поиск разрешённых аудиозаписей…"
    )
    sent = 0
    missing = []

    for index, (artist, title) in enumerate(tracks, start=1):
        try:
            result = await asyncio.to_thread(find_licensed_audio, artist, title)
            if result is None:
                missing.append(f"{artist} — {title}")
            else:
                data, filename, license_url = result
                await message.answer_audio(
                    audio=BufferedInputFile(data, filename=filename),
                    caption=(
                        f"{artist} — {title}\n"
                        f"Источник: Internet Archive\nЛицензия: {license_url}"
                    )[:1024],
                )
                sent += 1
        except Exception:
            log.exception("Track processing failed: %s — %s", artist, title)
            missing.append(f"{artist} — {title}")

        if index % 5 == 0:
            try:
                await status.edit_text(
                    f"🔎 Обработано {index}/{len(tracks)}. Отправлено: {sent}."
                )
            except Exception:
                pass

    report = [f"Готово. Отправлено: {sent} из {len(tracks)}."]
    if missing:
        report.append("\nНе найдено в разрешённых источниках:")
        report.extend("• " + item for item in missing[:30])
        if len(missing) > 30:
            report.append(f"…и ещё {len(missing) - 30}")
    await status.edit_text("\n".join(report))


async def health(request: web.Request):
    return web.json_response({"status": "ok"})


async def on_startup(app: web.Application):
    if not RENDER_EXTERNAL_URL:
        raise RuntimeError(
            "RENDER_EXTERNAL_URL is missing. Deploy this app as a Render Web Service."
        )
    webhook_url = RENDER_EXTERNAL_URL + WEBHOOK_PATH
    await bot.set_webhook(
        url=webhook_url,
        secret_token=WEBHOOK_SECRET,
        allowed_updates=dp.resolve_used_update_types(),
    )
    log.info("Webhook configured: %s", webhook_url)


async def on_cleanup(app: web.Application):
    await bot.session.close()


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
        handle_in_background=True,
    ).register(app, path=WEBHOOK_PATH)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    log.info("Starting Telegram bot webhook server")
    web.run_app(
        create_app(),
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000")),
    )
