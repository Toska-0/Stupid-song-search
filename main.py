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

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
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
# Search selections are kept per chat/user while this Render instance is running.
PENDING: dict[tuple[int, int], dict] = {}
USER_SETTINGS: dict[int, dict] = {}
CUSTOM_SOURCES: dict[int, list[dict]] = {}
ADD_SOURCE_WAIT: set[int] = set()
PAGE_SIZE = 8

def user_settings(user_id: int) -> dict:
    return USER_SETTINGS.setdefault(user_id, {"freetouse": True, "jamendo": True, "archive": True})


def settings_keyboard(user_id: int) -> InlineKeyboardMarkup:
    settings = user_settings(user_id)
    rows = []
    for key, label in (("freetouse", "Free To Use"), ("jamendo", "Jamendo"), ("archive", "Internet Archive")):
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
    enabled = sum(bool(settings.get(key, True)) for key in ("freetouse", "jamendo", "archive"))
    custom_count = len(CUSTOM_SOURCES.get(user_id, []))
    return (
        "⚙️ <b>НАСТРОЙКИ ПОИСКА</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"Встроенные источники: <b>{enabled}/3 включено</b>\n"
        f"Собственные источники: <b>{custom_count}/5</b>\n\n"
        "<i>Нажми на название источника, чтобы изменить его состояние.</i>\n"
        "<i>Кнопка 🗑 удаляет собственный источник.</i>"
    )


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
    req = urllib.request.Request(url, headers={"User-Agent": "ToskaTrackListBot/4.0"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("response too large")
    return data


def request_json(url: str) -> dict:
    return json.loads(request_bytes(url).decode("utf-8"))


def match_scores(artist: str, title: str, found_artist: str, found_title: str) -> tuple[float, float]:
    wanted_title, actual_title = normalize(title), normalize(found_title)
    wanted_artist, actual_artist = normalize(artist), normalize(found_artist)
    title_score = SequenceMatcher(None, wanted_title, actual_title).ratio()
    artist_score = SequenceMatcher(None, wanted_artist, actual_artist).ratio()
    if wanted_artist and (wanted_artist in actual_artist or actual_artist in wanted_artist):
        artist_score = max(artist_score, 0.96)
    return title_score, artist_score


def candidate_ok(artist: str, title: str, found_artist: str, found_title: str) -> tuple[bool, float]:
    title_score, artist_score = match_scores(artist, title, found_artist, found_title)
    # Strict thresholds intentionally prefer a miss over sending unrelated speech/audio.
    ok = title_score >= 0.88 and artist_score >= 0.82
    return ok, title_score * 0.55 + artist_score * 0.45


def search_freetouse(artist: str, title: str) -> tuple[list[dict], str | None]:
    query = urllib.parse.urlencode({"query": f"{artist} {title}", "limit": 30, "order": "downloads", "sort": "desc"})
    payload = request_json("https://api.freetouse.com/v3/music/tracks/search?" + query)
    found = []
    for track in payload.get("data") or []:
        names = []
        for entry in track.get("artists") or []:
            if isinstance(entry, list) and len(entry) > 1 and isinstance(entry[1], dict):
                names.append(str(entry[1].get("name") or ""))
            elif isinstance(entry, dict):
                names.append(str(entry.get("name") or ""))
        found_artist = ", ".join(x for x in names if x)
        found_title = str(track.get("title") or "")
        ok, score = candidate_ok(artist, title, found_artist, found_title)
        mp3_url = str((track.get("files") or {}).get("mp3") or "").strip()
        if ok and mp3_url:
            found.append({
                "artist": found_artist, "title": found_title, "source": "Free To Use",
                "score": score, "url": mp3_url, "kind": "url"
            })
    return found, None if found else "Совпадение не найдено"


def search_jamendo(artist: str, title: str) -> tuple[list[dict], str | None]:
    if not JAMENDO_CLIENT_ID:
        return [], "Нужен ключ Jamendo"
    params = {
        "client_id": JAMENDO_CLIENT_ID, "format": "json", "namesearch": title,
        "artist_name": artist, "limit": 30, "order": "relevance",
        "audiodlformat": "mp32", "include": "musicinfo"
    }
    payload = request_json("https://api.jamendo.com/v3.0/tracks/?" + urllib.parse.urlencode(params))
    found = []
    for track in payload.get("results") or []:
        found_artist = str(track.get("artist_name") or "")
        found_title = str(track.get("name") or "")
        ok, score = candidate_ok(artist, title, found_artist, found_title)
        if ok and track.get("audiodownload_allowed") is True and track.get("id"):
            found.append({
                "artist": found_artist, "title": found_title, "source": "Jamendo",
                "score": score, "track_id": str(track["id"]), "kind": "jamendo"
            })
    return found, None if found else "Нет точного совпадения"


def search_archive(artist: str, title: str) -> tuple[list[dict], str | None]:
    query = f'mediatype:audio AND title:"{title.replace(chr(34), "")}"'
    params = urllib.parse.urlencode({
        "q": query, "fl[]": ["identifier", "title", "creator"], "rows": 30, "page": 1, "output": "json"
    }, doseq=True)
    docs = (request_json("https://archive.org/advancedsearch.php?" + params).get("response") or {}).get("docs") or []
    found = []
    for doc in docs:
        creator = doc.get("creator", "")
        found_artist = ", ".join(map(str, creator)) if isinstance(creator, list) else str(creator)
        found_title = str(doc.get("title") or "")
        ok, score = candidate_ok(artist, title, found_artist, found_title)
        if not ok or not doc.get("identifier"):
            continue
        metadata = request_json("https://archive.org/metadata/" + urllib.parse.quote(str(doc["identifier"]), safe=""))
        license_url = str((metadata.get("metadata") or {}).get("licenseurl") or "")
        license_lower = license_url.lower()
        if not ("creativecommons.org/licenses/" in license_lower or "creativecommons.org/publicdomain/" in license_lower):
            continue
        for item in metadata.get("files") or []:
            name = str(item.get("name") or "")
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                continue
            if name.lower().endswith(".mp3") and 0 < size <= MAX_AUDIO_SIZE:
                url = "https://archive.org/download/" + urllib.parse.quote(str(doc["identifier"]), safe="") + "/" + urllib.parse.quote(name, safe="/")
                found.append({
                    "artist": found_artist, "title": found_title, "source": "Internet Archive",
                    "score": score, "url": url, "kind": "url", "license": license_url
                })
                break
    return found, None if found else "Нет MP3 с разрешённой лицензией"


def search_custom_source(source: dict, artist: str, title: str) -> tuple[list[dict], str | None]:
    query = urllib.parse.quote(f"{artist} {title}")
    url = source["url"].replace("{query}", query).replace(
        "{artist}", urllib.parse.quote(artist)
    ).replace("{title}", urllib.parse.quote(title))
    if not url.startswith("https://"):
        return [], "Нужен HTTPS URL"
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return [], "Недопустимый адрес источника"
    payload = request_json(url)
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        records = payload.get("results") or payload.get("data") or payload.get("tracks") or []
    else:
        records = []
    found = []
    for record in records[:30]:
        if not isinstance(record, dict):
            continue
        found_artist = str(record.get("artist") or record.get("artist_name") or "")
        found_title = str(record.get("title") or record.get("name") or "")
        audio_url = str(record.get("url") or record.get("audio_url") or record.get("download_url") or "")
        ok, score = candidate_ok(artist, title, found_artist, found_title)
        if ok and audio_url.startswith("https://"):
            found.append({
                "artist": found_artist, "title": found_title, "source": source["name"],
                "score": score, "url": audio_url, "kind": "url"
            })
    return found, None if found else "Нет точного совпадения"


def find_candidates(artist: str, title: str, user_id: int) -> tuple[list[dict], str]:
    all_candidates = []
    reasons = []
    settings = user_settings(user_id)
    searchers = []
    if settings.get("freetouse", True):
        searchers.append(search_freetouse)
    if settings.get("jamendo", True):
        searchers.append(search_jamendo)
    if settings.get("archive", True):
        searchers.append(search_archive)
    for searcher in searchers:
        try:
            candidates, reason = searcher(artist, title)
            all_candidates.extend(candidates)
            if reason:
                reasons.append(reason)
        except Exception:
            log.exception("Search source failed: %s — %s", artist, title)
            reasons.append("Источник временно недоступен")
    for source in CUSTOM_SOURCES.get(user_id, []):
        if not source.get("enabled", True):
            continue
        try:
            candidates, reason = search_custom_source(source, artist, title)
            all_candidates.extend(candidates)
            if reason:
                reasons.append(reason)
        except Exception:
            log.exception("Custom source failed: %s", source.get("name"))
            reasons.append("Собственный источник недоступен")
    # Keep one best, strict match per requested track; deduplicate same source/url.
    unique = {}
    for item in all_candidates:
        key = (item.get("source"), item.get("url") or item.get("track_id"))
        if key not in unique or item["score"] > unique[key]["score"]:
            unique[key] = item
    ranked = sorted(unique.values(), key=lambda x: x["score"], reverse=True)
    if ranked:
        return ranked[:3], ""
    if reasons and all(x == "Нужен ключ Jamendo" for x in reasons):
        return [], "Нужен ключ Jamendo"
    if any("временно недоступен" in x for x in reasons):
        return [], "Источники недоступны"
    return [], "Точное совпадение не найдено"


def download_candidate(candidate: dict, requested_title: str) -> tuple[bytes, str, str]:
    if candidate["kind"] == "jamendo":
        if not JAMENDO_CLIENT_ID:
            raise ValueError("Jamendo key missing")
        url = "https://api.jamendo.com/v3.0/tracks/file/?" + urllib.parse.urlencode({
            "client_id": JAMENDO_CLIENT_ID, "id": candidate["track_id"],
            "audioformat": "mp32", "action": "download"
        })
    else:
        url = candidate["url"]
    req = urllib.request.Request(url, headers={"User-Agent": "ToskaTrackListBot/4.0"})
    with urllib.request.urlopen(req, timeout=45) as response:
        content_type = response.headers.get("Content-Type", "").lower()
        data = response.read(MAX_AUDIO_SIZE + 1)
    if not data:
        raise ValueError("Пустой файл")
    if len(data) > MAX_AUDIO_SIZE:
        raise ValueError("Файл больше 48 МБ")
    if "text/html" in content_type or data[:15].lstrip().lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("Вместо аудио пришла веб-страница")
    is_mp3 = data[:3] == b"ID3" or any(
        data[pos] == 0xFF and (data[pos + 1] & 0xE0) == 0xE0
        for pos in range(min(len(data) - 1, 4096))
    )
    if not is_mp3:
        raise ValueError("Файл не является MP3")
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", requested_title).strip("._") or "track"
    if not filename.lower().endswith(".mp3"):
        filename += ".mp3"
    source = candidate["source"]
    if candidate.get("license"):
        source += " · CC/Public Domain"
    return data, filename, source


def selection_key(message: Message, user_id: int) -> tuple[int, int]:
    return (message.chat.id, user_id)


def render_selection(state: dict) -> tuple[str, InlineKeyboardMarkup]:
    items = state["items"]
    page = state["page"]
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    start = page * PAGE_SIZE
    chunk = items[start:start + PAGE_SIZE]
    selected = state["selected"]
    lines = [
        "🎧 <b>РЕЗУЛЬТАТЫ ПОИСКА</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"Найдено: <b>{len(items)} из {state['total']}</b>",
        f"Выбрано: <b>{len(selected)}</b> · Страница <b>{page + 1}/{pages}</b>",
        "",
        "<i>Нажми на трек, чтобы изменить выбор.</i>",
        ""
    ]
    keyboard = []
    for offset, item in enumerate(chunk, start=start):
        original = item["index"]
        checked = original in selected
        mark = "☑️" if checked else "⬜"
        artist = html.escape(item["requested_artist"])
        title = html.escape(item["requested_title"])
        found_artist = html.escape(item["candidate"]["artist"])
        found_title = html.escape(item["candidate"]["title"])
        source = html.escape(item["candidate"]["source"])
        lines.append(f"{mark} <b>{original + 1}. {artist} — {title}</b>")
        lines.append(f"<blockquote>Совпадение: {found_artist} — {found_title}\nИсточник: {source}</blockquote>")
        keyboard.append([InlineKeyboardButton(
            text=f"{mark} {original + 1}. {item['requested_title'][:32]}",
            callback_data=f"tog:{state['id']}:{original}"
        )])
    if not chunk:
        lines.append("Ничего не найдено. Попробуй другой список.")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"pg:{state['id']}:{page-1}"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"pg:{state['id']}:{page+1}"))
    if nav:
        keyboard.append(nav)
    keyboard.append([
        InlineKeyboardButton(text="Выделить все", callback_data=f"all:{state['id']}"),
        InlineKeyboardButton(text="Снять все", callback_data=f"none:{state['id']}")
    ])
    keyboard.append([InlineKeyboardButton(
        text=f"⬇️ Скачать выбранное ({len(selected)})",
        callback_data=f"dl:{state['id']}"
    )])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


async def update_selection_message(callback: CallbackQuery, state: dict):
    text, markup = render_selection(state)
    await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "🎵 <b>МУЗЫКАЛЬНЫЙ ПОИСК</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Пришли список композиций — я найду доступные MP3 и покажу результаты для выбора.\n\n"
        "<b>Формат одной строки:</b>\n"
        "<blockquote><code>Исполнитель — Название трека</code></blockquote>\n"
        "<b>Лимит:</b> до 300 композиций.\n\n"
        "⚙️ Источники поиска: /settings\n"
        "ℹ️ Помощь: /help",
        parse_mode=ParseMode.HTML
    )


@dp.message(Command("settings"))
async def settings_command(message: Message):
    await message.answer(
        settings_text(message.from_user.id),
        reply_markup=settings_keyboard(message.from_user.id),
        parse_mode=ParseMode.HTML
    )


@dp.callback_query(F.data.startswith("src:"))
async def source_settings_callback(callback: CallbackQuery):
    user_id = callback.from_user.id
    data = callback.data.split(":")
    if len(data) == 2 and data[1] in {"freetouse", "jamendo", "archive"}:
        settings = user_settings(user_id)
        settings[data[1]] = not settings.get(data[1], True)
        await callback.message.edit_text(
            settings_text(user_id), reply_markup=settings_keyboard(user_id),
            parse_mode=ParseMode.HTML
        )
        await callback.answer("Настройка сохранена")
        return
    if len(data) == 2 and data[1] == "add":
        ADD_SOURCE_WAIT.add(user_id)
        await callback.answer()
        await callback.message.answer(
            "➕ <b>ДОБАВЛЕНИЕ ИСТОЧНИКА</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "Отправь название и URL одной строкой:\n"
            "<blockquote><code>Название | https://example.com/search?q={query}</code></blockquote>"
            "<b>Параметры запроса:</b> <code>{query}</code>, <code>{artist}</code>, <code>{title}</code>.\n\n"
            "<b>Формат ответа API:</b> JSON-массив или объект с массивом <code>results</code>, <code>data</code> либо <code>tracks</code>.\n"
            "У каждого результата должны быть поля <code>artist</code>, <code>title</code> и <code>url</code>.\n"
            "Ссылка на аудио должна начинаться с <code>https://</code>.",
            parse_mode=ParseMode.HTML
        )
        return
    if len(data) == 3 and data[1] == "custom":
        try:
            index = int(data[2])
            sources = CUSTOM_SOURCES.get(user_id, [])
            if 0 <= index < len(sources):
                sources[index]["enabled"] = not sources[index].get("enabled", True)
                await callback.message.edit_text(
                    settings_text(user_id), reply_markup=settings_keyboard(user_id),
                    parse_mode=ParseMode.HTML
                )
                await callback.answer("Настройка сохранена")
                return
        except (ValueError, IndexError):
            pass
    if len(data) == 3 and data[1] == "del":
        try:
            index = int(data[2])
            sources = CUSTOM_SOURCES.get(user_id, [])
            if 0 <= index < len(sources):
                removed = sources.pop(index)
                await callback.message.edit_text(
                    settings_text(user_id), reply_markup=settings_keyboard(user_id),
                    parse_mode=ParseMode.HTML
                )
                await callback.answer(f"Удалён: {removed['name'][:40]}")
                return
        except (ValueError, IndexError):
            pass
    await callback.answer("Неизвестная настройка", show_alert=True)


@dp.message(Command("help"))
async def help_command(message: Message):
    await start(message)


@dp.message(F.text)
async def receive_track_list(message: Message):
    user_id = message.from_user.id
    if user_id in ADD_SOURCE_WAIT:
        ADD_SOURCE_WAIT.discard(user_id)
        parts = (message.text or "").split("|", 1)
        if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
            await message.answer(
                "⚠️ <b>НЕВЕРНЫЙ ФОРМАТ</b>\n"
                "Отправь данные так:\n"
                "<blockquote><code>Название | https://адрес/search?q={query}</code></blockquote>",
                parse_mode=ParseMode.HTML
            )
            return
        name, url = parts[0].strip()[:50], parts[1].strip()
        if not url.startswith("https://") or not urllib.parse.urlparse(url).hostname:
            await message.answer("⚠️ Источник должен иметь корректный HTTPS-адрес.")
            return
        if not any(token in url for token in ("{query}", "{artist}", "{title}")):
            await message.answer(
                "⚠️ В URL нужен хотя бы один параметр: <code>{query}</code>, "
                "<code>{artist}</code> или <code>{title}</code>.",
                parse_mode=ParseMode.HTML
            )
            return
        sources = CUSTOM_SOURCES.setdefault(user_id, [])
        if len(sources) >= 5:
            await message.answer("⚠️ Достигнут лимит: не более 5 собственных источников.")
            return
        sources.append({"name": name, "url": url, "enabled": True})
        await message.answer(
            "✅ <b>ИСТОЧНИК ДОБАВЛЕН</b>\n"
            f"<blockquote>{html.escape(name)}</blockquote>"
            "Он включён и будет участвовать в поиске.\n"
            "Управление источниками: /settings.",
            parse_mode=ParseMode.HTML,
            reply_markup=settings_keyboard(user_id)
        )
        return

    tracks = parse_track_list(message.text or "")
    if not tracks:
        await message.answer(
            "⚠️ <b>НЕ УДАЛОСЬ РАСПОЗНАТЬ СПИСОК</b>\n"
            "Добавь каждую композицию с новой строки в формате:\n"
            "<blockquote><code>Исполнитель — Название трека</code></blockquote>",
            parse_mode=ParseMode.HTML
        )
        return
    status = await message.answer(
        "🔎 <b>ПОИСК НАЧАЛСЯ</b>\n"
        f"Композиции в списке: <b>{len(tracks)}</b>\n"
        "Проверяю доступные источники. Скачивание пока не запускается.",
        parse_mode=ParseMode.HTML
    )
    found_items = []
    missing = []
    for index, (artist, title) in enumerate(tracks):
        candidates, reason = await asyncio.to_thread(find_candidates, artist, title, message.from_user.id)
        if candidates:
            found_items.append({
                "index": index, "requested_artist": artist, "requested_title": title,
                "candidate": candidates[0], "alternatives": candidates[1:]
            })
        else:
            missing.append((index, artist, title, reason))
        if (index + 1) % 5 == 0:
            try:
                await status.edit_text(
                    "🔎 <b>ИДЁТ ПОИСК</b>\n"
                    f"Проверено: <b>{index + 1}/{len(tracks)}</b>\n"
                    f"Найдено: <b>{len(found_items)}</b>",
                    parse_mode=ParseMode.HTML
                )
            except Exception:
                pass
    if not found_items:
        # No matches means there is nothing to select or download.
        PENDING.pop(selection_key(message, message.from_user.id), None)
        lines = [
            "🔎 <b>ПОИСК ЗАВЕРШЁН</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"Найдено: <b>0 из {len(tracks)}</b>",
            "",
            "Не удалось найти ни одной композиции.",
            "<i>Проверь написание исполнителя и названия или включи другие источники в /settings.</i>",
            "",
            "<b>Без совпадений:</b>"
        ]
        for i, artist, title, reason in missing[:12]:
            lines.append(
                f"\n{i + 1}. <b>{html.escape(artist)} — {html.escape(title)}</b>"
                f"\n<blockquote>«{html.escape(reason)}»</blockquote>"
            )
        if len(missing) > 12:
            lines.append(f"\n…и ещё {len(missing) - 12} треков без совпадений.")
        await status.edit_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return

    state_id = secrets.token_hex(4)
    state = {
        "id": state_id, "total": len(tracks), "items": found_items,
        "selected": {item["index"] for item in found_items}, "page": 0, "missing": missing,
        "downloading": False
    }
    PENDING[selection_key(message, message.from_user.id)] = state
    text, markup = render_selection(state)
    if missing:
        # Compact failure reasons; keep the long per-track detail out of the main selection screen.
        preview = "\n".join(
            f"• {i + 1}. {html.escape(a)} — {html.escape(t)} <blockquote>«{html.escape(reason)}»</blockquote>"
            for i, a, t, reason in missing[:8]
        )
        if len(missing) > 8:
            preview += f"\n…и ещё {len(missing) - 8} без совпадений."
        text += f"\n\n<b>Не найдено: {len(missing)}</b>"
        if preview:
            text += "\n" + preview
    try:
        await status.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except Exception:
        await message.answer(text[:4000], reply_markup=markup, parse_mode=ParseMode.HTML)


@dp.callback_query(F.data.startswith(("tog:", "pg:", "all:", "none:", "dl:")))
async def selection_callback(callback: CallbackQuery):
    try:
        action, state_id, *args = callback.data.split(":")
        state = PENDING.get((callback.message.chat.id, callback.from_user.id))
        if not state or state["id"] != state_id:
            await callback.answer("Список устарел. Отправь его ещё раз.", show_alert=True)
            return
        if state["downloading"]:
            await callback.answer("Загрузка уже идёт.")
            return
        if action == "tog":
            index = int(args[0])
            if index in state["selected"]:
                state["selected"].remove(index)
            else:
                state["selected"].add(index)
            await update_selection_message(callback, state)
            await callback.answer()
        elif action == "pg":
            state["page"] = max(0, min(int(args[0]), max(0, (len(state["items"]) - 1) // PAGE_SIZE)))
            await update_selection_message(callback, state)
            await callback.answer()
        elif action == "all":
            state["selected"] = set(range(len(state["items"])))
            await update_selection_message(callback, state)
            await callback.answer("Выбраны все найденные треки")
        elif action == "none":
            state["selected"].clear()
            await update_selection_message(callback, state)
            await callback.answer("Выбор снят")
        elif action == "dl":
            if not state["selected"]:
                await callback.answer("Сначала выбери хотя бы один трек.", show_alert=True)
                return
            state["downloading"] = True
            chosen = [item for item in state["items"] if item["index"] in state["selected"]]
            await callback.message.edit_text(
                "⬇️ <b>ЗАГРУЗКА ТРЕКОВ</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Подготовлено к отправке: <b>{len(chosen)}</b>\n"
                "Скачиваю и отправляю MP3-файлы…",
                parse_mode=ParseMode.HTML
            )
            sent, failed = 0, []
            for item in chosen:
                candidate = item["candidate"]
                try:
                    data, filename, source = await asyncio.to_thread(
                        download_candidate, candidate, item["requested_title"]
                    )
                    await callback.message.answer_audio(
                        audio=BufferedInputFile(data, filename=filename),
                        caption=f"{item['requested_artist']} — {item['requested_title']}\nИсточник: {source}"[:1024]
                    )
                    sent += 1
                except Exception as exc:
                    log.exception("Download failed: %s — %s", item["requested_artist"], item["requested_title"])
                    failed.append((item["requested_artist"], item["requested_title"], "MP3 недоступен"))
            result = (
                "✅ <b>ЗАГРУЗКА ЗАВЕРШЕНА</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Успешно отправлено: <b>{sent} из {len(chosen)}</b>"
            )
            if failed:
                result += f"\n\n⚠️ <b>НЕ УДАЛОСЬ ОТПРАВИТЬ: {len(failed)}</b>"
                for artist, title, reason in failed[:15]:
                    result += (
                        f"\n{html.escape(artist)} — {html.escape(title)}"
                        f"\n<blockquote>«{html.escape(reason)}»</blockquote>"
                    )
                if len(failed) > 15:
                    result += f"\n…и ещё {len(failed) - 15}."
            await callback.message.edit_text(result, parse_mode=ParseMode.HTML)
            PENDING.pop((callback.message.chat.id, callback.from_user.id), None)
            await callback.answer("Загрузка завершена")
    except Exception:
        log.exception("Selection callback failed")
        await callback.answer("Не удалось выполнить действие. Попробуй ещё раз.", show_alert=True)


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
    web.run_app(create_app(), host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
