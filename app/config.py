"""Configuration loading: config.toml + Spotify credentials from spotdl config."""

import json
import os
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

with open(PROJECT_ROOT / "config.toml", "rb") as f:
    _cfg = tomllib.load(f)

HOST = _cfg["server"]["host"]
PORT = _cfg["server"]["port"]
LIBRARY_DIR = Path(_cfg["library"]["directory"]).expanduser().resolve()
MAX_CONCURRENT = _cfg["downloads"]["max_concurrent"]
TMP_BASE = Path(_cfg["downloads"]["tmp_dir"])
YT_TIMEOUT = _cfg["downloads"]["yt_timeout"]
SPOTDL_TIMEOUT = _cfg["downloads"]["spotdl_timeout"]
COOKIES_FROM_BROWSER = (_cfg["downloads"].get("cookies_from_browser") or "").strip()
_raw_cookie_file = (_cfg["downloads"].get("cookies_file") or "").strip()
COOKIES_FILE = Path(_raw_cookie_file).expanduser() if _raw_cookie_file else None
JS_RUNTIMES = (_cfg["downloads"].get("js_runtimes") or "").strip()
MB_EMAIL = _cfg["musicbrainz"]["user_agent_email"]
# Env var wins; config.toml value is a fallback for machines without it.
ACOUSTID_API_KEY = (os.environ.get("ACOUSTID_API_KEY")
                    or _cfg.get("acoustid", {}).get("api_key") or "").strip()


def spotify_credentials() -> tuple[str, str] | None:
    """Return (client_id, client_secret) from the spotdl config file, if present."""
    path = Path(_cfg["spotify"]["config_file"]).expanduser()
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    cid, secret = data.get("client_id"), data.get("client_secret")
    if cid and secret:
        return cid, secret
    return None
