"""Audio preview: streams the exact track audio via yt-dlp.

YouTube/YT Music URLs stream directly. Spotify track IDs are first resolved
to their YouTube Music video (the same audio spotdl would download), then
streamed. Resolutions are cached in-memory for an hour.
"""

import re
import subprocess
import threading
import time

from .config import COOKIES_FILE, COOKIES_FROM_BROWSER, JS_RUNTIMES

YTDLP = [
    "yt-dlp", "-f", "bestaudio", "-o", "-", "--no-playlist", "--no-part",
    "--no-cache-dir", "--no-progress", "-q",
]
if COOKIES_FILE:
    YTDLP = [*YTDLP, "--cookies", str(COOKIES_FILE)]
elif COOKIES_FROM_BROWSER:
    YTDLP = [*YTDLP, "--cookies-from-browser", COOKIES_FROM_BROWSER]
if JS_RUNTIMES:
    YTDLP = [*YTDLP, "--js-runtimes", JS_RUNTIMES]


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


# --- Streaming --------------------------------------------------------------

def iter_ytdl_stream(url: str, chunk_size: int = 65536):
    """Yield chunks of raw audio from yt-dlp for the given URL.

    Raises RuntimeError with yt-dlp's reason when the stream can't start
    (e.g. YouTube 429 bot-checks) so failures are visible instead of
    silently returning an empty 200.
    """
    proc = subprocess.Popen(
        [*YTDLP, url],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    error_tail = ""
    try:
        while True:
            chunk = proc.stdout.read(chunk_size)
            if not chunk:
                break
            yield chunk
        if proc.stderr:
            error_tail = proc.stderr.read().decode("utf-8", "replace").strip()[-400:]
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
        if proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
    if proc.returncode not in (0, None):
        msg = f"yt-dlp failed ({proc.returncode}): {error_tail}"
        print(f"[preview] {msg}", flush=True)
        raise RuntimeError(msg)


def resolve_stream_url(url: str, title: str = "", artist: str = "") -> tuple[str | None, str]:
    """Return (yt-dlp-ready URL, content_type). Spotify URLs are resolved."""
    spot = re.search(r"open\.spotify\.com/track/([A-Za-z0-9]+)", url)
    if spot:
        resolved = resolve_spotify_to_ytm(spot.group(1), title, artist)
        return (resolved, "audio/webm; codecs=opus")
    return (url, "audio/webm; codecs=opus")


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
