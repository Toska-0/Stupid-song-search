import json
import logging
import os
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

log = logging.getLogger("track-list-bot")
SEARCH_TIMEOUT = 18
MAX_AUDIO_SIZE = 48 * 1024 * 1024
JAMENDO_CLIENT_ID = os.getenv("JAMENDO_CLIENT_ID", "").strip()
SEARCH_POOL = ThreadPoolExecutor(max_workers=12)
CUSTOM_SOURCES: dict[int, list[dict]] = {}

def normalize(value: str) -> str:
    value = (value or "").lower().replace("&", " and ")
    value = re.sub(r"\(.*?\)|\[.*?\]", " ", value)
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())

def tokens(value: str) -> set[str]:
    stop = {"the", "a", "an", "feat", "ft", "featuring", "and", "with", "x", "vs"}
    return {t for t in normalize(value).split() if len(t) > 1 and t not in stop}

def request_json(url: str, timeout: int = SEARCH_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": "ToskaTrackListBot/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000).decode("utf-8"))

def match_scores(artist, title, fa, ft):
    wt, at = normalize(title), normalize(ft)
    wa, aa = normalize(artist), normalize(fa)
    ts = SequenceMatcher(None, wt, at).ratio()
    ars = SequenceMatcher(None, wa, aa).ratio()
    tw, tg = tokens(title), tokens(ft)
    aw, ag = tokens(artist), tokens(fa)
    if tw and tg: ts = max(ts, len(tw & tg) / len(tw))
    if aw and ag: ars = max(ars, len(aw & ag) / max(1, len(aw)))
    if wa and (wa in aa or aa in wa): ars = max(ars, 0.92)
    if wt and (wt in at or at in wt): ts = max(ts, 0.92)
    first = normalize(artist.split(",")[0].split("&")[0].split(" feat")[0].split(" ft")[0])
    if first and first in aa: ars = max(ars, 0.9)
    return ts, ars

def candidate_ok(artist, title, fa, ft, strict=False):
    ts, ars = match_scores(artist, title, fa, ft)
    if strict:
        ok = ts >= 0.82 and ars >= 0.72
    else:
        ok = (ts >= 0.72 and ars >= 0.55) or (ts >= 0.9 and ars >= 0.4) or (ts >= 0.85 and bool(tokens(artist) & tokens(fa)))
    return ok, ts * 0.6 + ars * 0.4

def search_deezer(artist, title):
    found, seen = [], set()
    for q in [f'artist:"{artist}" track:"{title}"', f"{artist} {title}", title]:
        try:
            payload = request_json("https://api.deezer.com/search/track?" + urllib.parse.urlencode({"q": q, "limit": 25}))
        except Exception:
            continue
        for tr in (payload.get("data") if isinstance(payload, dict) else []) or []:
            fa = str((tr.get("artist") or {}).get("name") or "")
            ft = str(tr.get("title") or tr.get("title_short") or "")
            preview = str(tr.get("preview") or "").strip()
            if not preview or preview in seen: continue
            ok, score = candidate_ok(artist, title, fa, ft, False)
            if ok:
                seen.add(preview)
                found.append({"artist": fa, "title": ft, "source": "Deezer · превью 30с", "score": score + 0.02, "url": preview, "kind": "url", "preview": True, "cover_url": str(((tr.get("album") or {}).get("cover_xl") or (tr.get("album") or {}).get("cover_big") or "")).strip()})
        if found: break
    return found, None if found else "Нет совпадения в Deezer"

def search_itunes(artist, title):
    found, seen = [], set()
    for q in [f"{artist} {title}", title]:
        try:
            payload = request_json("https://itunes.apple.com/search?" + urllib.parse.urlencode({"term": q, "media": "music", "entity": "song", "limit": 25}))
        except Exception:
            continue
        for tr in (payload.get("results") if isinstance(payload, dict) else []) or []:
            fa, ft = str(tr.get("artistName") or ""), str(tr.get("trackName") or "")
            preview = str(tr.get("previewUrl") or "").strip()
            if preview.startswith("http://"): preview = "https://" + preview[7:]
            if not preview or preview in seen: continue
            ok, score = candidate_ok(artist, title, fa, ft, False)
            if ok:
                seen.add(preview)
                found.append({"artist": fa, "title": ft, "source": "iTunes · превью 30с", "score": score, "url": preview, "kind": "url", "preview": True, "cover_url": str(tr.get("artworkUrl600") or tr.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")})
        if found: break
    return found, None if found else "Нет совпадения в iTunes"

def search_freetouse(artist, title):
    found, seen = [], set()
    for q in [f"{artist} {title}", title]:
        try:
            payload = request_json("https://api.freetouse.com/v3/music/tracks/search?" + urllib.parse.urlencode({"query": q, "limit": 30, "order": "downloads", "sort": "desc"}))
        except Exception:
            continue
        for tr in payload.get("data") or []:
            names = []
            for e in tr.get("artists") or []:
                if isinstance(e, list) and len(e) > 1 and isinstance(e[1], dict): names.append(str(e[1].get("name") or ""))
                elif isinstance(e, dict): names.append(str(e.get("name") or ""))
            fa, ft = ", ".join(x for x in names if x), str(tr.get("title") or "")
            mp3 = str((tr.get("files") or {}).get("mp3") or "").strip()
            if not mp3 or mp3 in seen: continue
            ok, score = candidate_ok(artist, title, fa, ft, True)
            if ok:
                seen.add(mp3)
                found.append({"artist": fa, "title": ft, "source": "Free To Use", "score": score + 0.05, "url": mp3, "kind": "url", "preview": False, "cover_url": str(tr.get("cover_url") or tr.get("image") or tr.get("artwork") or tr.get("thumbnail") or "")})
        if found: break
    return found, None if found else "Совпадение не найдено"

def search_jamendo(artist, title):
    if not JAMENDO_CLIENT_ID: return [], "Нужен ключ Jamendo"
    found, seen = [], set()
    for extra in [{"namesearch": title, "artist_name": artist}, {"namesearch": title}, {"search": f"{artist} {title}"}]:
        params = {"client_id": JAMENDO_CLIENT_ID, "format": "json", "limit": 30, "order": "relevance", "audiodlformat": "mp32", "include": "musicinfo", **extra}
        try:
            payload = request_json("https://api.jamendo.com/v3.0/tracks/?" + urllib.parse.urlencode(params))
        except Exception:
            continue
        for tr in payload.get("results") or []:
            fa, ft, tid = str(tr.get("artist_name") or ""), str(tr.get("name") or ""), str(tr.get("id") or "")
            if not tid or tid in seen: continue
            ok, score = candidate_ok(artist, title, fa, ft, True)
            if ok and tr.get("audiodownload_allowed") is True:
                seen.add(tid)
                found.append({"artist": fa, "title": ft, "source": "Jamendo", "score": score + 0.04, "track_id": tid, "kind": "jamendo", "preview": False, "cover_url": str(tr.get("image") or "")})
        if found: break
    return found, None if found else "Нет точного совпадения"

def search_yandex(artist, title, token):
    if not token:
        return [], "Личный токен Яндекс Музыки не добавлен"
    try:
        from yandex_music import Client
        client = Client(token).init()
        payload = client.search(f"{artist} {title}", type_="track")
        tracks = getattr(getattr(payload, "tracks", None), "results", None) or []
    except Exception as exc:
        log.warning("Yandex Music search failed (%s)", type(exc).__name__)
        return [], "Яндекс Музыка: токен недействителен или сервис недоступен"
    found = []
    for track in tracks[:30]:
        fa = ", ".join(str(getattr(a, "name", "")) for a in (getattr(track, "artists", None) or []))
        ft = str(getattr(track, "title", "") or "")
        track_id = str(getattr(track, "id", "") or "")
        if not track_id:
            continue
        ok, score = candidate_ok(artist, title, fa, ft, False)
        if ok:
            albums = getattr(track, "albums", None) or []
            cover_uri = str(getattr(albums[0], "cover_uri", "") or "") if albums else ""
            cover_url = cover_uri.replace("%%", "400x400")
            if cover_url and not cover_url.startswith(("https://", "http://")):
                cover_url = "https://" + cover_url.lstrip("/")
            found.append({"artist": fa, "title": ft, "source": "Яндекс Музыка", "score": score + 0.06,
                          "track_id": track_id, "kind": "yandex", "preview": False, "cover_url": cover_url})
    return found, None if found else "Нет совпадения в Яндекс Музыке"

def search_archive(artist, title):
    safe_t, safe_a = title.replace('"', ""), artist.replace('"', "")
    found, seen = [], set()
    for query in [f'mediatype:audio AND title:"{safe_t}" AND creator:"{safe_a}"', f'mediatype:audio AND title:"{safe_t}"']:
        try:
            params = urllib.parse.urlencode({"q": query, "fl[]": ["identifier", "title", "creator"], "rows": 20, "page": 1, "output": "json"}, doseq=True)
            docs = (request_json("https://archive.org/advancedsearch.php?" + params).get("response") or {}).get("docs") or []
        except Exception:
            continue
        for doc in docs:
            creator = doc.get("creator", "")
            fa = ", ".join(map(str, creator)) if isinstance(creator, list) else str(creator)
            ft, ident = str(doc.get("title") or ""), str(doc.get("identifier") or "")
            if not ident or ident in seen: continue
            ok, score = candidate_ok(artist, title, fa, ft, True)
            if not ok: continue
            try:
                meta = request_json("https://archive.org/metadata/" + urllib.parse.quote(ident, safe=""))
            except Exception:
                continue
            lic = str((meta.get("metadata") or {}).get("licenseurl") or "").lower()
            if "creativecommons.org/licenses/" not in lic and "creativecommons.org/publicdomain/" not in lic: continue
            for item in meta.get("files") or []:
                name = str(item.get("name") or "")
                try: size = int(item.get("size") or 0)
                except (TypeError, ValueError): continue
                if name.lower().endswith(".mp3") and 0 < size <= MAX_AUDIO_SIZE:
                    url = "https://archive.org/download/" + urllib.parse.quote(ident, safe="") + "/" + urllib.parse.quote(name, safe="/")
                    seen.add(ident)
                    found.append({"artist": fa, "title": ft, "source": "Internet Archive", "score": score, "url": url, "kind": "url", "license": lic, "preview": False, "cover_url": str((meta.get("metadata") or {}).get("image") or "")})
                    break
        if found: break
    return found, None if found else "Нет MP3 с разрешённой лицензией"

def search_custom_source(source, artist, title):
    q = urllib.parse.quote(f"{artist} {title}")
    url = source["url"].replace("{query}", q).replace("{artist}", urllib.parse.quote(artist)).replace("{title}", urllib.parse.quote(title))
    if not url.startswith("https://"): return [], "Нужен HTTPS URL"
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"): return [], "Недопустимый адрес"
    payload = request_json(url)
    records = payload if isinstance(payload, list) else (payload.get("results") or payload.get("data") or payload.get("tracks") or []) if isinstance(payload, dict) else []
    found = []
    for rec in records[:30]:
        if not isinstance(rec, dict): continue
        fa = str(rec.get("artist") or rec.get("artist_name") or "")
        ft = str(rec.get("title") or rec.get("name") or "")
        audio = str(rec.get("url") or rec.get("audio_url") or rec.get("download_url") or rec.get("preview") or "")
        if audio.startswith("http://"): audio = "https://" + audio[7:]
        ok, score = candidate_ok(artist, title, fa, ft, False)
        if ok and audio.startswith("https://"):
            found.append({"artist": fa, "title": ft, "source": source["name"], "score": score, "url": audio, "kind": "url", "preview": True, "cover_url": str(rec.get("cover_url") or rec.get("image") or rec.get("artwork") or rec.get("thumbnail") or "")})
    return found, None if found else "Нет точного совпадения"

SEARCHERS = {"deezer": search_deezer, "itunes": search_itunes, "freetouse": search_freetouse, "jamendo": search_jamendo, "archive": search_archive}

def find_candidates(artist, title, user_id, user_settings_fn, yandex_token=None):
    all_c, reasons = [], []
    settings = user_settings_fn(user_id)
    futs = [SEARCH_POOL.submit(fn, artist, title) for key, fn in SEARCHERS.items() if settings.get(key, True)]
    if yandex_token:
        futs.append(SEARCH_POOL.submit(search_yandex, artist, title, yandex_token))
    for src in CUSTOM_SOURCES.get(user_id, []):
        if src.get("enabled", True):
            futs.append(SEARCH_POOL.submit(search_custom_source, src, artist, title))
    for fut in futs:
        try:
            cands, reason = fut.result(timeout=SEARCH_TIMEOUT + 5)
            all_c.extend(cands)
            if reason: reasons.append(reason)
        except Exception:
            log.exception("Search failed: %s — %s", artist, title)
            reasons.append("Источник временно недоступен")
    unique = {}
    for item in all_c:
        key = (item.get("source"), item.get("url") or item.get("track_id"))
        if key not in unique or item["score"] > unique[key]["score"]:
            unique[key] = item
    ranked = sorted(unique.values(), key=lambda x: x["score"], reverse=True)
    if ranked:
        full = [x for x in ranked if not x.get("preview")]
        return (full + [x for x in ranked if x.get("preview")])[:5], ""
    if reasons and all(x == "Нужен ключ Jamendo" for x in reasons): return [], "Нужен ключ Jamendo"
    yandex_error = next((x for x in reasons if x.startswith("Яндекс Музыка:")), None)
    if yandex_error: return [], yandex_error
    if any("временно недоступен" in x for x in reasons): return [], "Источники недоступны"
    return [], "Точное совпадение не найдено"


def download_cover(candidate):
    """Fetch and normalize album artwork for Telegram's audio thumbnail."""
    cover_url = str(candidate.get("cover_url") or "").strip()
    if cover_url.startswith("//"):
        cover_url = "https:" + cover_url
    elif cover_url and not cover_url.startswith(("https://", "http://")):
        cover_url = "https://" + cover_url.lstrip("/")
    if not cover_url.startswith("https://"):
        return None
    try:
        from PIL import Image
        from io import BytesIO
        req = urllib.request.Request(cover_url, headers={"User-Agent": "ToskaTrackListBot/5.0"})
        with urllib.request.urlopen(req, timeout=12) as response:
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
        log.info("Album artwork unavailable (%s)", type(exc).__name__)
        return None

def download_candidate(candidate, requested_title, yandex_token=None):
    if candidate["kind"] == "yandex":
        if not yandex_token:
            raise ValueError("Личный токен Яндекс Музыки не найден")
        from yandex_music import Client
        client = Client(yandex_token).init()
        track = client.tracks([candidate["track_id"]])[0]
        infos = track.get_download_info()
        if not infos:
            raise ValueError("Яндекс Музыка не предоставила варианты загрузки")
        infos.sort(key=lambda info: getattr(info, "bitrate_in_kbps", 0) or 0, reverse=True)
        url = infos[0].get_direct_link()
    elif candidate["kind"] == "jamendo":
        if not JAMENDO_CLIENT_ID: raise ValueError("Jamendo key missing")
        url = "https://api.jamendo.com/v3.0/tracks/file/?" + urllib.parse.urlencode({"client_id": JAMENDO_CLIENT_ID, "id": candidate["track_id"], "audioformat": "mp32", "action": "download"})
    else:
        url = candidate["url"]
    req = urllib.request.Request(url, headers={"User-Agent": "ToskaTrackListBot/5.0"})
    with urllib.request.urlopen(req, timeout=45) as r:
        ctype = r.headers.get("Content-Type", "").lower()
        data = r.read(MAX_AUDIO_SIZE + 1)
    if not data: raise ValueError("Пустой файл")
    if len(data) > MAX_AUDIO_SIZE: raise ValueError("Файл больше 48 МБ")
    if "text/html" in ctype or data[:15].lstrip().lower().startswith((b"<!doctype html", b"<html")): raise ValueError("Вместо аудио пришла веб-страница")
    is_mp3 = data[:3] == b"ID3" or any(data[pos] == 0xFF and (data[pos + 1] & 0xE0) == 0xE0 for pos in range(min(len(data) - 1, 4096)))
    is_audio = is_mp3 or b"ftyp" in data[:64] or "audio" in ctype or "mpeg" in ctype or "mp4" in ctype
    if not is_audio and not candidate.get("preview"): raise ValueError("Файл не является аудио")
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", requested_title).strip("._") or "track"
    if not filename.lower().endswith((".mp3", ".m4a")): filename += ".mp3" if is_mp3 else ".m4a"
    source = candidate["source"]
    if candidate.get("license"): source += " · CC/Public Domain"
    return data, filename, source
