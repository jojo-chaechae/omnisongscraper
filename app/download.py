"""Download runners: yt-dlp (YouTube/YT Music) and spotdl (Spotify) → opus.

Ported robustness from MPDimport: global 60s backoff on any 429, retry with
backoff on 403, per-URL retries. Files land in the staging dir as track.opus.
"""

import re
import shlex
import subprocess
import threading
import time
from pathlib import Path

from .config import (
    COOKIES_FILE,
    COOKIES_FROM_BROWSER,
    JS_RUNTIMES,
    SPOTDL_TIMEOUT,
    TMP_BASE,
    YT_TIMEOUT,
)

_global_backoff_until = 0.0
_backoff_lock = threading.Lock()
_429_seen_lock = threading.Lock()
_429_seen = 0.0


def _trigger_backoff() -> None:
    global _global_backoff_until
    with _backoff_lock:
        _global_backoff_until = time.time() + 60


def _wait_for_backoff() -> None:
    while True:
        with _backoff_lock:
            remaining = _global_backoff_until - time.time()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 5))


def _run_with_retries(cmd: list[str], label: str, timeout: int) -> subprocess.CompletedProcess:
    """Run a download command with 429 global backoff + 403 retries."""
    max_attempts = 4
    last: subprocess.CompletedProcess | None = None
    for attempt in range(1, max_attempts + 1):
        _wait_for_backoff()
        last = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if last.returncode == 0:
            return last
        err = last.stderr or last.stdout
        if attempt < max_attempts:
            if "429" in err or "Too Many Requests" in err:
                print(f"[{label}] 429 → 60s global backoff (attempt {attempt}/{max_attempts})", flush=True)
                _trigger_backoff()
                continue
            if "403" in err:
                print(f"[{label}] 403 (attempt {attempt}/{max_attempts}), retrying in {attempt * 3}s", flush=True)
                time.sleep(attempt * 3)
                continue
            print(f"[{label}] transient error (attempt {attempt}/{max_attempts}), retrying", flush=True)
            time.sleep(2)
            continue
    assert last is not None
    return last


def _find_opus(tmpdir: Path) -> Path:
    for p in tmpdir.glob("*.opus"):
        return p
    raise RuntimeError("No .opus file produced in staging dir")


def _yt_shared_arg_str() -> str:
    """yt-dlp CLI args shared by direct calls and spotdl (single string)."""
    parts: list[str] = []
    if COOKIES_FILE:
        parts.append(f"--cookies {shlex.quote(str(COOKIES_FILE))}")
    elif COOKIES_FROM_BROWSER:
        parts.append(f"--cookies-from-browser {shlex.quote(COOKIES_FROM_BROWSER)}")
    if JS_RUNTIMES:
        parts.append(f"--js-runtimes {shlex.quote(JS_RUNTIMES)}")
    return " ".join(parts)


def _yt_cookies_args() -> list[str]:
    s = _yt_shared_arg_str()
    return s.split() if s else []


def download_yt(url: str, tmpdir: Path) -> Path:
    cmd = [
        "yt-dlp", "-x", "--audio-format", "opus",
        "--no-playlist", "--no-embed-metadata", "--no-write-info-json",
        "--no-cache-dir", "--output", str(tmpdir / "track.%(ext)s"),
        *_yt_cookies_args(),
        url,
    ]
    result = _run_with_retries(cmd, "yt-dlp", YT_TIMEOUT)
    if result.returncode != 0:
        raise RuntimeError(f"yt-dlp failed:\n{result.stderr[-2000:]}")
    return _find_opus(tmpdir)


def download_spotify(url: str, tmpdir: Path) -> Path:
    cmd = [
        "spotdl", url,
        "--output", str(tmpdir / "track.{output-ext}"),
        "--format", "opus", "--print-errors", "--overwrite", "force",
    ]
    if ydl_arg := _yt_shared_arg_str():
        # spotdl passes --yt-dlp-args through yt-dlp's own CLI parser
        cmd += ["--yt-dlp-args", ydl_arg]
    result = _run_with_retries(cmd, "spotdl", SPOTDL_TIMEOUT)
    if result.returncode != 0:
        raise RuntimeError(f"spotdl failed:\n{result.stderr[-2000:]}")
    return _find_opus(tmpdir)


def make_staging(job_id: int, track_idx: int) -> Path:
    d = TMP_BASE / f"job{job_id}_{track_idx}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def is_yt_url(url: str) -> bool:
    return bool(re.match(r"https?://(?:www\.|music\.)?(?:youtube\.com|youtu\.be)/", url))


def download_spotify_via_ytm(url: str, tmpdir: Path, source: dict | None) -> Path:
    """Download the exact YT Music video the preview would stream.

    spotdl resolves Spotify URLs to its own YT video, which can differ from
    the one the preview streams (preview.py resolve_spotify_to_ytm). Download
    that same video with yt-dlp so what you heard is what gets imported;
    fall back to spotdl when resolution or download fails.
    """
    spot = re.search(r"open\.spotify\.com/track/([A-Za-z0-9]+)", url)
    if spot:
        from .preview import resolve_spotify_to_ytm
        src = source or {}
        resolved = resolve_spotify_to_ytm(spot.group(1), src.get("title", ""), src.get("artist", ""))
        if resolved:
            try:
                return download_yt(resolved, tmpdir)
            except Exception as e:
                print(f"[download] preview-matching YT download failed ({e}), falling back to spotdl",
                      flush=True)
    return download_spotify(url, tmpdir)


def download(url: str, tmpdir: Path, source: dict | None = None) -> Path:
    """Dispatch to the right downloader based on URL. Returns the opus path."""
    if is_yt_url(url):
        return download_yt(url, tmpdir)
    if source:
        return download_spotify_via_ytm(url, tmpdir, source)
    return download_spotify(url, tmpdir)
