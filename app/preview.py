"""Audio preview: serves the exact track audio via yt-dlp.

YouTube/YT Music URLs are downloaded directly. Spotify track IDs are first
resolved to their YouTube Music video (the same audio spotdl would download),
then downloaded. Resolutions are cached in-memory for an hour.

The audio is written to a small on-disk cache and served as a normal file with
HTTP range support instead of being piped straight out of yt-dlp. A pipe can't
seek: the browser gets no Content-Length, so it can't know the duration or
jump to a position. A cached file gives it both.
"""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from starlette.responses import Response, StreamingResponse

from .config import COOKIES_FILE, COOKIES_FROM_BROWSER, JS_RUNTIMES, TMP_BASE

_YTDLP_BASE = [
    "yt-dlp", "-f", "bestaudio/best", "--no-playlist", "--no-part",
    "--no-cache-dir", "--no-progress", "-q",
]
if COOKIES_FILE:
    _YTDLP_BASE = [*_YTDLP_BASE, "--cookies", str(COOKIES_FILE)]
elif COOKIES_FROM_BROWSER:
    _YTDLP_BASE = [*_YTDLP_BASE, "--cookies-from-browser", COOKIES_FROM_BROWSER]
if JS_RUNTIMES:
    _YTDLP_BASE = [*_YTDLP_BASE, "--js-runtimes", JS_RUNTIMES]

# Used by validate_stream only.
YTDLP = _YTDLP_BASE


def _pick_thumbnail(thumbnails: list) -> str | None:
    if not thumbnails:
        return None
    return thumbnails[-1].get("url") if isinstance(thumbnails[-1], dict) else None


# --- Spotify → YT Music resolution cache ------------------------------------

_resolve_cache: dict[str, tuple[float, str | None]] = {}
_resolve_lock = threading.Lock()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _pick_best_result(results: list, title: str, artist: str):
    """Score YTM search results by title/artist overlap; return best or None."""
    n_title, n_artist = _norm(title), _norm(artist)
    scored = []
    for r in results:
        vid = r.get("videoId")
        if not vid:
            continue
        rt = _norm(r.get("title") or "")
        ra = _norm(" ".join(a.get("name", "") for a in r.get("artists") or []))
        score = 0
        if n_title and rt == n_title:
            score += 40
        elif n_title and rt and n_title in rt:
            score += 25
        if n_artist and ra and (ra == n_artist or n_artist in ra or ra in n_artist):
            score += 30
        scored.append((score, r))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    return scored[0][1]


def resolve_spotify_to_ytm(spotify_id: str, title: str = "", artist: str = "") -> str | None:
    """Return a YT Music watch URL for a Spotify track, or None.

    Query ladder: "artist title" → "title" → "first-artist title", each
    ranked by title/artist overlap — the first raw result is often wrong.
    """
    key = f"{spotify_id}|{title}|{artist}"
    now = time.time()
    with _resolve_lock:
        hit = _resolve_cache.get(key)
        if hit and now - hit[0] < 3600:
            return hit[1]
    video_id: str | None = None
    try:
        from ytmusicapi import YTMusic
        ytm = YTMusic()
        primary = artist.split(",")[0].strip() if artist else ""
        queries = [f"{artist} {title}".strip(), title, f"{primary} {title}".strip()]
        seen: set[str] = set()
        for q in queries:
            if not q or q in seen:
                continue
            seen.add(q)
            results = ytm.search(q, filter="songs", limit=8)
            best = _pick_best_result(results, title, artist)
            if best:
                video_id = best["videoId"]
                break
    except Exception:
        video_id = None
    with _resolve_lock:
        _resolve_cache[key] = (now, video_id)
    return f"https://music.youtube.com/watch?v={video_id}" if video_id else None


# --- Seekable preview cache -------------------------------------------------

PREVIEW_CACHE = TMP_BASE / "previews"
PREVIEW_TIMEOUT = 180          # seconds per download
PREVIEW_TTL = 6 * 3600         # drop cached previews older than this
PREVIEW_KEEP = 40              # ...and keep at most this many around

_cache_locks: dict[str, threading.Lock] = {}
_cache_locks_lock = threading.Lock()


class PreviewUnavailable(RuntimeError):
    """No playable stream (or yt-dlp failed) — surfaced to the UI."""


_MEDIA_TYPES = {
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
}


def _media_type(path: Path) -> str:
    return _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _key(stream_url: str) -> str:
    return hashlib.sha1(stream_url.encode("utf-8")).hexdigest()[:20]


def _cached_file(key: str) -> Path | None:
    for p in PREVIEW_CACHE.glob(f"{key}.*"):
        if p.is_file():
            os.utime(p, None)  # touch: LRU order is by mtime
            return p
    return None


def _prune_cache() -> None:
    try:
        entries = sorted(PREVIEW_CACHE.glob("*.*"),
                         key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    now = time.time()
    for i, p in enumerate(entries):
        try:
            if i >= PREVIEW_KEEP or now - p.stat().st_mtime > PREVIEW_TTL:
                p.unlink()
        except OSError:
            pass


def _lock_for(key: str) -> threading.Lock:
    with _cache_locks_lock:
        return _cache_locks.setdefault(key, threading.Lock())


def _download(stream_url: str, key: str) -> Path:
    """Download into the cache (private temp dir first, then atomic rename)."""
    PREVIEW_CACHE.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix=f"{key}-", dir=PREVIEW_CACHE))
    try:
        proc = subprocess.run(
            [*_YTDLP_BASE, "-o", str(tmpdir / f"{key}.%(ext)s"), stream_url],
            capture_output=True, text=True, timeout=PREVIEW_TIMEOUT,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()[-400:]
            raise PreviewUnavailable(f"yt-dlp failed ({proc.returncode}): {err}")
        produced = [p for p in tmpdir.iterdir() if p.is_file() and p.stat().st_size > 0]
        if not produced:
            raise PreviewUnavailable("yt-dlp produced no audio")
        src = max(produced, key=lambda p: p.stat().st_size)
        dest = PREVIEW_CACHE / src.name
        os.replace(src, dest)
        return dest
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def cached_preview(url: str, title: str = "", artist: str = "") -> Path:
    """Return the cached audio file for a track URL, downloading it if needed.

    Identical concurrent requests share one download (per-key lock), so a seek
    or a second tab doesn't start a second yt-dlp.
    """
    stream_url = resolve_stream_url(url, title, artist)
    if not stream_url:
        raise PreviewUnavailable("No matching YouTube Music video found")
    key = _key(stream_url)
    hit = _cached_file(key)
    if hit:
        return hit
    with _lock_for(key):
        hit = _cached_file(key)  # another request may have finished it
        if hit:
            return hit
        path = _download(stream_url, key)
        _prune_cache()
        return path


def warm_preview(url: str, title: str = "", artist: str = "") -> None:
    """Start caching a track in the background; failures are left to playback."""
    try:
        cached_preview(url, title, artist)
    except Exception as e:  # noqa: BLE001 — preview-info already reported ok/not
        print(f"[preview] warm failed: {e}", flush=True)


class _Unsatisfiable(Exception):
    pass


def _range_of(header: str | None, size: int) -> tuple[int, int] | None:
    """Parse a single-range Range header into (start, end), inclusive.

    Returns None when the header should be ignored (absent, multi-range,
    malformed) and the whole file can be sent. Raises _Unsatisfiable when the
    range is syntactically fine but starts past the end of the file (416).
    """
    if not header:
        return None
    m = re.match(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$", header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return None
    if m.group(1):
        start = int(m.group(1))
        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
    else:  # suffix range: the last N bytes
        start = max(0, size - int(m.group(2)))
        end = size - 1
    if start >= size:
        raise _Unsatisfiable()
    if start > end:
        return None
    return (start, end)


def _iter_file(path: Path, start: int, length: int, chunk_size: int = 65536):
    with open(path, "rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            chunk = f.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def audio_response(path: Path, range_header: str | None, head: bool = False) -> Response:
    """Serve a cached preview file, honouring Range so the player can seek."""
    size = path.stat().st_size
    media_type = _media_type(path)
    headers = {
        "Accept-Ranges": "bytes",
        # Cache hits touch mtime (LRU), so no validators here on purpose —
        # an ETag/Last-Modified derived from it would change on every request.
        # max-age is enough: seeks then come out of the browser cache.
        "Cache-Control": "private, max-age=3600",
    }
    try:
        span = _range_of(range_header, size)
    except _Unsatisfiable:
        return Response(status_code=416, headers={
            **headers,
            "Content-Range": f"bytes */{size}",
        })
    status = 200
    if span is None:
        start, length = 0, size
        headers["Content-Length"] = str(size)
    else:
        start, end = span
        length = end - start + 1
        status = 206
        headers["Content-Length"] = str(length)
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if head:
        return Response(status_code=status, headers=headers, media_type=media_type)
    return StreamingResponse(_iter_file(path, start, length),
                             media_type=media_type, status_code=status, headers=headers)


def resolve_stream_url(url: str, title: str = "", artist: str = "") -> str | None:
    """Return the yt-dlp-ready URL for a track; Spotify URLs are resolved."""
    spot = re.search(r"open\.spotify\.com/track/([A-Za-z0-9]+)", url)
    if spot:
        return resolve_spotify_to_ytm(spot.group(1), title, artist)
    return url


def validate_stream(url: str) -> str | None:
    """Check yt-dlp can resolve formats for a URL without downloading.

    Returns an error message, or None if the stream is playable.
    """
    try:
        result = subprocess.run(
            [*YTDLP, "--simulate", "--no-warnings", url],
            capture_output=True, text=True, timeout=45,
        )
    except subprocess.TimeoutExpired:
        return "validation timed out"
    if result.returncode != 0:
        err = (result.stderr or result.stdout).strip()[-300:]
        return f"yt-dlp: {err}"
    return None
