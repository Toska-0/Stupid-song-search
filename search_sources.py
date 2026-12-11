import logging
import re
import urllib.request
from difflib import SequenceMatcher
from io import BytesIO

log = logging.getLogger("track-list-bot")
MAX_AUDIO_SIZE = 48 * 1024 * 1024


def normalize(value: str) -> str:
    value = (value or "").lower().replace("&", " and ")
    value = re.sub(r"\(.*?\)|\[.*?\]", " ", value)
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def tokens(value: str) -> set[str]:
    stop = {"the", "a", "an", "feat", "ft", "featuring", "and", "with", "x", "vs"}
    return {t for t in normalize(value).split() if len(t) > 1 and t not in stop}


def match_scores(artist, title, found_artist, found_title):
    wt, at = normalize(title), normalize(found_title)
    wa, aa = normalize(artist), normalize(found_artist)
    title_score = SequenceMatcher(None, wt, at).ratio()
    artist_score = SequenceMatcher(None, wa, aa).ratio()
    tw, tg = tokens(title), tokens(found_title)
    aw, ag = tokens(artist), tokens(found_artist)
    if tw and tg:
        title_score = max(title_score, len(tw & tg) / len(tw))
    if aw and ag:
        artist_score = max(artist_score, len(aw & ag) / max(1, len(aw)))
    if wa and (wa in aa or aa in wa):
        artist_score = max(artist_score, 0.92)
    if wt and (wt in at or at in wt):
        title_score = max(title_score, 0.92)
    first = normalize(artist.split(",")[0].split("&")[0].split(" feat")[0].split(" ft")[0])
    if first and first in aa:
        artist_score = max(artist_score, 0.9)
    return title_score, artist_score


def candidate_ok(artist, title, found_artist, found_title):
    title_score, artist_score = match_scores(artist, title, found_artist, found_title)
    ok = (
        (title_score >= 0.72 and artist_score >= 0.55)
        or (title_score >= 0.9 and artist_score >= 0.4)
        or (title_score >= 0.85 and bool(tokens(artist) & tokens(found_artist)))
    )
    return ok, title_score * 0.6 + artist_score * 0.4


def find_candidates(artist, title, user_id=None, user_settings_fn=None, yandex_token=None):
    if not yandex_token:
        return [], "Личный токен Яндекс Музыки не добавлен"
    try:
        from yandex_music import Client
        client = Client(yandex_token).init()
        result = client.search(f"{artist} {title}", type_="track")
        tracks = getattr(getattr(result, "tracks", None), "results", None) or []
    except Exception as exc:
        log.warning("Yandex Music search failed (%s)", type(exc).__name__)
        return [], "Яндекс Музыка: токен недействителен или сервис недоступен"

    found = []
    for track in tracks[:30]:
        found_artist = ", ".join(
            str(getattr(item, "name", "") or "")
            for item in (getattr(track, "artists", None) or [])
            if getattr(item, "name", None)
        )
        found_title = str(getattr(track, "title", "") or "")
        track_id = str(getattr(track, "id", "") or "")
        if not track_id:
            continue
        ok, score = candidate_ok(artist, title, found_artist, found_title)
        if not ok:
            continue

        albums = getattr(track, "albums", None) or []
        cover_uri = str(getattr(albums[0], "cover_uri", "") or "") if albums else ""
        cover_url = cover_uri.replace("%%", "400x400")
        if cover_url and not cover_url.startswith(("https://", "http://")):
            cover_url = "https://" + cover_url.lstrip("/")
        found.append({
            "artist": found_artist or artist,
            "title": found_title or title,
            "source": "Яндекс Музыка",
            "score": score,
            "track_id": track_id,
            "album_id": str(getattr(albums[0], "id", "") or "") if albums else "",
            "kind": "yandex",
            "preview": False,
            "cover_url": cover_url,
        })

    found.sort(key=lambda item: item["score"], reverse=True)
    return found[:5], None if found else "Совпадение не найдено в Яндекс Музыке"


def download_cover(candidate):
    """Fetch and normalize Yandex album artwork for Telegram."""
    cover_url = str(candidate.get("cover_url") or "").strip()
    if cover_url.startswith("//"):
        cover_url = "https:" + cover_url
    elif cover_url and not cover_url.startswith(("https://", "http://")):
        cover_url = "https://" + cover_url.lstrip("/")
    if not cover_url.startswith("https://"):
        return None
    try:
        from PIL import Image
        request = urllib.request.Request(
            cover_url, headers={"User-Agent": "ToskaTrackListBot/5.0"}
        )
        with urllib.request.urlopen(request, timeout=12) as response:
            raw = response.read(5 * 1024 * 1024 + 1)
        if not raw or len(raw) > 5 * 1024 * 1024:
            return None
        image = Image.open(BytesIO(raw)).convert("RGB")
        image.thumbnail((320, 320), Image.Resampling.LANCZOS)
        output = BytesIO()
        quality = 88
        while quality >= 45:
            output.seek(0)
            output.truncate(0)
            image.save(output, format="JPEG", quality=quality, optimize=True)
            if output.tell() < 190 * 1024:
                return output.getvalue()
            quality -= 8
        return None
    except Exception as exc:
        log.info("Yandex album artwork unavailable (%s)", type(exc).__name__)
        return None


def download_candidate(candidate, requested_title, yandex_token=None):
    if not yandex_token:
        raise ValueError("Личный токен Яндекс Музыки не найден")
    if candidate.get("kind") != "yandex":
        raise ValueError("Поддерживается только источник Яндекс Музыка")

    from yandex_music import Client
    client = Client(yandex_token).init()
    album_id = str(candidate.get("album_id") or "")
    lookup_id = f"{candidate['track_id']}:{album_id}" if album_id else candidate["track_id"]
    tracks = client.tracks([lookup_id])
    if not tracks:
        raise ValueError("Трек не найден в Яндекс Музыке")
    track = tracks[0]
    infos = track.get_download_info()
    if not infos:
        raise ValueError("Яндекс Музыка не предоставила варианты загрузки")
    infos.sort(
        key=lambda info: getattr(info, "bitrate_in_kbps", 0) or 0,
        reverse=True,
    )
    url = infos[0].get_direct_link()
    request = urllib.request.Request(
        url, headers={"User-Agent": "ToskaTrackListBot/5.0"}
    )
    with urllib.request.urlopen(request, timeout=45) as response:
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
    is_audio = (
        is_mp3 or b"ftyp" in data[:64]
        or "audio" in content_type or "mpeg" in content_type or "mp4" in content_type
    )
    if not is_audio:
        raise ValueError("Полученный файл не распознан как аудио")

    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", requested_title).strip("._") or "track"
    extension = ".mp3" if is_mp3 else ".m4a"
    if not filename.lower().endswith((".mp3", ".m4a")):
        filename += extension
    return data, filename, "Яндекс Музыка"


def _track_to_candidate(track):
    """Convert a Yandex Track or TrackShort into the bot's download candidate."""
    if getattr(track, "track", None):
        track = track.track
    artists = getattr(track, "artists", None) or []
    artist = ", ".join(
        str(getattr(item, "name", "") or "")
        for item in artists if getattr(item, "name", None)
    )
    title = str(getattr(track, "title", "") or "Без названия")
    track_id = str(getattr(track, "id", "") or "")
    albums = getattr(track, "albums", None) or []
    cover_uri = str(getattr(albums[0], "cover_uri", "") or "") if albums else ""
    cover_url = cover_uri.replace("%%", "400x400")
    if cover_url and not cover_url.startswith(("https://", "http://")):
        cover_url = "https://" + cover_url.lstrip("/")
    if not track_id:
        return None
    return {
        "artist": artist or "Неизвестный исполнитель",
        "title": title,
        "source": "Яндекс Музыка",
        "score": 1.0,
        "track_id": track_id,
        "album_id": str(getattr(albums[0], "id", "") or getattr(track, "album_id", "") or "") if albums else str(getattr(track, "album_id", "") or ""),
        "kind": "yandex",
        "preview": False,
        "cover_url": cover_url,
    }


def resolve_yandex_url(url, yandex_token):
    """
    Resolve a Yandex Music track or playlist URL.
    Returns (kind, data, error), where kind is 'track' or 'playlist'.
    """
    if not yandex_token:
        return None, None, "Сначала добавьте личный токен Яндекс Музыки."
    from urllib.parse import urlparse
    from yandex_music import Client

    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not re.fullmatch(r"music\.yandex\.(?:[a-z]{2,3}|com\.[a-z]{2})", host):
        return None, None, "Поддерживаются только ссылки Яндекс Музыки."

    client = Client(yandex_token).init()
    path = parsed.path

    track_match = re.search(r"/(?:album/(\d+)/)?track/(\d+)", path)
    if track_match:
        album_id, track_id = track_match.groups()
        lookup_id = f"{track_id}:{album_id}" if album_id else track_id
        tracks = client.tracks([lookup_id])
        if not tracks:
            return None, None, "Не удалось получить этот трек из Яндекс Музыки."
        candidate = _track_to_candidate(tracks[0])
        if not candidate:
            return None, None, "В ссылке не найден идентификатор трека."
        return "track", candidate, None

    uuid_match = re.search(r"/playlists/((?:lk|pl|ch)\.[0-9a-fA-F-]{16,}|[0-9a-fA-F-]{16,})", path)
    if uuid_match:
        playlist = client.playlist(uuid_match.group(1))
    else:
        playlist_match = re.search(r"/users/([^/]+)/playlists/([^/]+)", path)
        if not playlist_match:
            return None, None, "Не удалось распознать ссылку. Нужна ссылка на трек или плейлист Яндекс Музыки."
        owner, kind = playlist_match.groups()
        if re.match(r"^(?:lk|pl|ch)\.[0-9a-fA-F-]{16,}$", kind):
            playlist = client.playlist(kind)
        else:
            if owner.isdigit():
                owner_id = owner
            else:
                search_result = client.search(owner, type_="user")
                users = getattr(getattr(search_result, "users", None), "results", None) or []
                if not users:
                    return None, None, "Не удалось определить владельца плейлиста."
                owner_id = str(getattr(users[0], "uid", None) or getattr(users[0], "id", ""))
            playlist = client.users_playlists(kind, owner_id)

    if not playlist:
        return None, None, "Не удалось загрузить плейлист. Проверьте, что он публичный и доступен."
    tracks = getattr(playlist, "tracks", None)
    if tracks is None and hasattr(playlist, "fetch_tracks"):
        tracks = playlist.fetch_tracks()
    candidates = []
    unresolved_ids = []
    for short in (tracks or [])[:300]:
        candidate = _track_to_candidate(short)
        if candidate:
            if candidate["title"] == "Без названия" or candidate["artist"] == "Неизвестный исполнитель":
                album_id = getattr(short, "album_id", None)
                lookup_id = f"{candidate['track_id']}:{album_id}" if album_id else candidate["track_id"]
                unresolved_ids.append(lookup_id)
            else:
                candidates.append(candidate)
    if unresolved_ids:
        try:
            full_tracks = client.tracks(unresolved_ids)
            for track in full_tracks or []:
                candidate = _track_to_candidate(track)
                if candidate:
                    candidates.append(candidate)
        except Exception:
            log.exception("Could not expand playlist track metadata")
    if not candidates:
        return None, None, "В плейлисте не удалось найти доступные треки."
    title = str(getattr(playlist, "title", "") or "Плейлист Яндекс Музыки")
    return "playlist", {"title": title, "tracks": candidates}, None
