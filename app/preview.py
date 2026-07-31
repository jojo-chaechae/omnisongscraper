"""Audio preview: streams the exact track audio via yt-dlp.

YouTube/YT Music URLs stream directly. Spotify track IDs are first resolved
to their YouTube Music video (the same audio spotdl would download), then
streamed. Resolutions are cached in-memory for an hour.
"""

import re
import subprocess
import threading
import time

YTDLP = [
    "yt-dlp", "-f", "bestaudio", "-o", "-", "--no-playlist", "--no-part",
    "--no-cache-dir", "--no-progress", "-q",
]


def _pick_thumbnail(thumbnails: list) -> str | None:
    if not thumbnails:
        return None
    return thumbnails[-1].get("url") if isinstance(thumbnails[-1], dict) else None


# --- Spotify → YT Music resolution cache ------------------------------------

_resolve_cache: dict[str, tuple[float, str | None]] = {}
_resolve_lock = threading.Lock()


def resolve_spotify_to_ytm(spotify_id: str, title: str = "", artist: str = "") -> str | None:
    """Return a YT Music watch URL for a Spotify track, or None."""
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
        query = f"{artist} {title}".strip()
        results = ytm.search(query, filter="songs", limit=5) if query else []
        for r in results:
            if not r.get("videoId"):
                continue
            video_id = r["videoId"]
            break
    except Exception:
        video_id = None
    with _resolve_lock:
        _resolve_cache[key] = (now, video_id)
    return f"https://music.youtube.com/watch?v={video_id}" if video_id else None


# --- Streaming --------------------------------------------------------------

def iter_ytdl_stream(url: str, chunk_size: int = 65536):
    """Yield chunks of raw audio from yt-dlp for the given URL."""
    proc = subprocess.Popen(
        [*YTDLP, url],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    try:
        while True:
            chunk = proc.stdout.read(chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        proc.stdout.close()
        proc.wait(timeout=10)


def resolve_stream_url(url: str, title: str = "", artist: str = "") -> tuple[str | None, str]:
    """Return (yt-dlp-ready URL, content_type). Spotify URLs are resolved."""
    spot = re.search(r"open\.spotify\.com/track/([A-Za-z0-9]+)", url)
    if spot:
        resolved = resolve_spotify_to_ytm(spot.group(1), title, artist)
        return (resolved, "audio/webm; codecs=opus")
    return (url, "audio/webm; codecs=opus")
