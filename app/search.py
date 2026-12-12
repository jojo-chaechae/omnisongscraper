"""Search adapters: YouTube Music (ytmusicapi) and Spotify (SpotipyFree).

Produces a unified TrackResult dataclass. Also expands album/playlist/track
URLs into a list of TrackResults for import jobs.
"""

import re
import threading
from dataclasses import dataclass, field, asdict

from SpotipyFree import Spotify
from ytmusicapi import YTMusic


@dataclass
class TrackResult:
    source: str                      # "ytmusic" | "spotify"
    title: str
    artist: str                      # joined primary artists, e.g. "Ado, Zedd"
    artists: list[str] = field(default_factory=list)
    album: str | None = None
    album_artist: str | None = None
    year: str | None = None
    duration: int | None = None      # seconds
    cover: str | None = None         # URL
    url: str = ""
    track_number: int | None = None
    disc_number: int | None = None
    is_explicit: bool = False
    isrc: str | None = None
    video_id: str | None = None
    spotify_id: str | None = None
    label: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Client singletons (lazy init, thread-safe)
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_ytm: YTMusic | None = None
_spf: Spotify | None = None


def _get_ytm() -> YTMusic:
    global _ytm
    with _lock:
        if _ytm is None:
            _ytm = YTMusic()
        return _ytm


def _get_spf() -> Spotify | None:
    """SpotipyFree (internal Spotify web API, no auth)."""
    global _spf
    with _lock:
        if _spf is None:
            _spf = Spotify()
        return _spf


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _join_artists(artists) -> str:
    if not artists:
        return "Unknown Artist"
    if isinstance(artists[0], str):
        return ", ".join(artists)
    names = [a.get("name") for a in artists if isinstance(a, dict) and a.get("name")]
    return ", ".join(names) or "Unknown Artist"


def _primary_artist(artists) -> str | None:
    """First (primary) artist from a credit list — features must not become
    the albumartist (Spotify's internal API lists them in album artists)."""
    if not artists:
        return None
    first = artists[0]
    if isinstance(first, str):
        return first
    if isinstance(first, dict) and first.get("name"):
        return first["name"]
    return None


def _cover_url(thumbnails) -> str | None:
    if not thumbnails:
        return None
    best = thumbnails[-1]
    return best.get("url") if isinstance(best, dict) else None


# ---------------------------------------------------------------------------
# YouTube Music
# ---------------------------------------------------------------------------

def search_ytmusic(query: str, limit: int = 15) -> list[TrackResult]:
    ytm = _get_ytm()
    try:
        results = ytm.search(query, filter="songs", limit=limit * 2)
    except Exception:
        return []
    out: list[TrackResult] = []
    for r in results:
        vid = r.get("videoId")
        if not vid:
            continue
        artists = r.get("artists") or []
        album = r.get("album") or {}
        title = r.get("title") or "Unknown"
        out.append(TrackResult(
            source="ytmusic",
            title=title,
            artist=_join_artists(artists),
            artists=[a.get("name") for a in artists if isinstance(a, dict) and a.get("name")],
            album=album.get("name"),
            album_artist=_primary_artist(album.get("artists")),
            year=str(r["year"]) if r.get("year") else None,
            duration=r.get("duration_seconds"),
            cover=_cover_url(r.get("thumbnails")),
            url=f"https://music.youtube.com/watch?v={vid}",
            track_number=r.get("trackNumber"),
            is_explicit=bool(r.get("isExplicit")),
            video_id=vid,
        ))
        if len(out) >= limit:
            break
    return out


def _ytm_single(video_id: str) -> TrackResult:
    """Metadata for a single YT Music video (falls back to bare URL)."""
    url = f"https://music.youtube.com/watch?v={video_id}"
    try:
        ytm = _get_ytm()
        song = ytm.get_song(video_id) or {}
        td = song.get("videoDetails") or {}
        title = td.get("title") or ""
        artists = td.get("author") or ""
        return TrackResult(
            source="ytmusic",
            title=title or video_id,
            artist=artists or "Unknown Artist",
            album=((song.get("microformat") or {}).get("pageDetails") or {}).get("album"),
            cover=_cover_url((td.get("thumbnail") or {}).get("thumbnails") or []),
            url=url,
            video_id=video_id,
        )
    except Exception:
        return TrackResult(source="ytmusic", title=video_id, artist="Unknown Artist",
                           url=url, video_id=video_id)


def _ytm_playlist(playlist_id: str) -> list[TrackResult]:
    ytm = _get_ytm()
    data = ytm.get_playlist(playlist_id)
    out: list[TrackResult] = []
    for i, r in enumerate(data.get("tracks") or [], start=1):
        vid = r.get("videoId")
        if not vid:
            continue
        artists = r.get("artists") or []
        album = r.get("album") or {}
        out.append(TrackResult(
            source="ytmusic",
            title=r.get("title") or "Unknown",
            artist=_join_artists(artists),
            artists=[a.get("name") for a in artists if isinstance(a, dict) and a.get("name")],
            album=album.get("name"),
            cover=_cover_url(r.get("thumbnails")),
            duration=r.get("duration_seconds"),
            url=f"https://music.youtube.com/watch?v={vid}",
            track_number=i,
            video_id=vid,
        ))
    return out


def _ytm_album(browse_id: str) -> list[TrackResult]:
    ytm = _get_ytm()
    data = ytm.get_album(browse_id) or {}
    out: list[TrackResult] = []
    artists = data.get("artists") or []
    album_artist = _primary_artist(artists) or _join_artists(artists)
    album = data.get("title") or data.get("name")
    cover = _cover_url(data.get("thumbnails"))
    year = str(data.get("year")) if data.get("year") else None
    for r in data.get("tracks") or []:
        vid = r.get("videoId")
        if not vid:
            continue
        tr = _ytm_single(vid)
        out.append(TrackResult(
            source="ytmusic",
            title=r.get("title") or tr.title,
            artist=_join_artists(r.get("artists") or []) or tr.artist,
            artists=[a.get("name") for a in (r.get("artists") or []) if isinstance(a, dict) and a.get("name")],
            album=album,
            album_artist=album_artist,
            year=year,
            duration=r.get("duration_seconds"),
            cover=cover or tr.cover,
            url=tr.url,
            track_number=r.get("trackNumber") or (len(out) + 1),
            video_id=vid,
        ))
    return out


def search_ytmusic_videos(query: str, limit: int = 8) -> list[TrackResult]:
    """YouTube (Music) video results — music videos, live sessions, covers.

    Channel name/title are NOT authoritative metadata (covers, mislabels,
    reuploads) — these are surfaced for browsing/preview only; import still
    attempts MusicBrainz but will usually fall back to source metadata.
    """
    ytm = _get_ytm()
    try:
        results = ytm.search(query, filter="videos", limit=limit * 2)
    except Exception:
        return []
    out: list[TrackResult] = []
    for r in results:
        vid = r.get("videoId")
        if not vid:
            continue
        artists = r.get("artists") or []
        title = r.get("title") or "Unknown"
        out.append(TrackResult(
            source="youtube",
            title=title,
            artist=_join_artists(artists),
            artists=[a.get("name") for a in artists if isinstance(a, dict) and a.get("name")],
            duration=r.get("duration_seconds"),
            cover=_cover_url(r.get("thumbnails")),
            url=f"https://music.youtube.com/watch?v={vid}",
            video_id=vid,
        ))
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Spotify
# ---------------------------------------------------------------------------

def _spf_search(query: str, limit: int = 15) -> list[TrackResult]:
    spf = _get_spf()
    try:
        results = spf.search(query, type="track")
    except Exception:
        return []
    out: list[TrackResult] = []
    for t in (results.get("tracks") or {}).get("items") or []:
        artists = t.get("artists") or []
        album = t.get("album") or {}
        out.append(TrackResult(
            source="spotify",
            title=t.get("name") or "Unknown",
            artist=_join_artists(artists),
            artists=[a.get("name") for a in artists if isinstance(a, dict) and a.get("name")],
            album=album.get("name"),
            album_artist=_primary_artist(album.get("artists")),
            year=_date_to_year(album.get("release_date") or album.get("date")),
            duration=(t.get("duration_ms") or 0) // 1000,
            cover=album.get("images") and album["images"][0].get("url"),
            url=t.get("external_urls", {}).get("spotify") or f"https://open.spotify.com/track/{t.get('id')}",
            track_number=t.get("track_number"),
            disc_number=t.get("disc_number"),
            is_explicit=bool(t.get("explicit")),
            isrc=(t.get("external_ids") or {}).get("isrc"),
            spotify_id=t.get("id") or t.get("track_id"),
        ))
        if len(out) >= limit:
            break
    return out


def _date_to_year(d) -> str | None:
    if isinstance(d, dict):
        d = d.get("isoString") or d.get("date")
    if not d or not isinstance(d, str):
        return None
    m = re.match(r"(\d{4})", d)
    year = m.group(1) if m else None
    return year if year and year != "0000" else None


def _spf_track(track_id: str) -> TrackResult:
    spf = _get_spf()
    try:
        t = spf.track(track_id)
    except Exception:
        t = {}
    artists = t.get("artists") or []
    album = t.get("album") or {}
    return TrackResult(
        source="spotify",
        title=t.get("name") or track_id,
        artist=_join_artists(artists),
        artists=[a.get("name") for a in artists if isinstance(a, dict) and a.get("name")],
        album=album.get("name"),
        album_artist=_primary_artist(album.get("artists")),
        year=_date_to_year(album.get("release_date") or album.get("date")),
        duration=(t.get("duration_ms") or 0) // 1000,
        cover=album.get("images") and album["images"][0].get("url"),
        url=f"https://open.spotify.com/track/{track_id}",
        track_number=t.get("track_number"),
        disc_number=t.get("disc_number"),
        isrc=(t.get("external_ids") or {}).get("isrc"),
        spotify_id=track_id,
        label=album.get("label") if isinstance(album.get("label"), str) else None,
    )


def _spf_album(album_id: str) -> list[TrackResult]:
    spf = _get_spf()
    try:
        album = spf.album(album_id)
    except Exception:
        return []
    items = (album.get("tracks") or {}).get("items") or []
    album_artist = _primary_artist(album.get("artists")) or _join_artists(album.get("artists") or [])
    album_name = album.get("name")
    cover = (album.get("images") or [{}])[0].get("url")
    year = _date_to_year(album.get("release_date") or album.get("date"))
    label = album.get("label") if isinstance(album.get("label"), str) else None
    out: list[TrackResult] = []
    for t in items:
        artists = t.get("artists") or []
        out.append(TrackResult(
            source="spotify",
            title=t.get("name") or "Unknown",
            artist=_join_artists(artists),
            artists=[a.get("name") for a in artists if isinstance(a, dict) and a.get("name")],
            album=album_name,
            album_artist=album_artist,
            year=year,
            duration=(t.get("duration_ms") or 0) // 1000,
            cover=cover,
            url=f"https://open.spotify.com/track/{t.get('id') or t.get('track_id')}",
            track_number=t.get("track_number"),
            disc_number=t.get("disc_number"),
            is_explicit=bool(t.get("explicit")),
            isrc=(t.get("external_ids") or {}).get("isrc"),
            spotify_id=t.get("id") or t.get("track_id"),
            label=label,
        ))
    return out


def _spf_playlist(playlist_id: str) -> list[TrackResult]:
    spf = _get_spf()
    try:
        data = spf.playlist(playlist_id)
    except Exception:
        return []
    out: list[TrackResult] = []
    for t in (data.get("tracks") or {}).get("items") or []:
        if not isinstance(t, dict) or not t.get("track"):
            continue
        track = t["track"]
        tid = track.get("id") or track.get("track_id")
        if not tid:
            continue
        out.append(_spf_track(tid))
    return out


# ---------------------------------------------------------------------------
# URL → tracklist expansion
# ---------------------------------------------------------------------------

def resolve_url(url: str) -> list[TrackResult]:
    """Turn a track/album/playlist URL into a list of TrackResults."""
    url = url.strip()
    m = re.search(r"(?:youtube\.com|music\.youtube\.com)/(?:watch\?v=|browse/)([A-Za-z0-9_-]{11})", url)
    if not m:
        m = re.search(r"youtu\.be/([A-Za-z0-9_-]{11})", url)
    if m:
        return [_ytm_single(m.group(1))]
    m = re.search(r"(?:youtube\.com|music\.youtube\.com)/playlist\?(?:.*&)?list=(PL[A-Za-z0-9_-]+|OLAK5uy_[A-Za-z0-9_-]+)", url)
    if m:
        return _ytm_playlist(m.group(1))
    m = re.search(r"music\.youtube\.com/browse/(MPREb_[A-Za-z0-9_-]+)", url)
    if m:
        return _ytm_album(m.group(1))
    m = re.search(r"open\.spotify\.com/track/([A-Za-z0-9]+)", url)
    if m:
        return [_spf_track(m.group(1))]
    m = re.search(r"open\.spotify\.com/album/([A-Za-z0-9]+)", url)
    if m:
        return _spf_album(m.group(1))
    m = re.search(r"open\.spotify\.com/playlist/([A-Za-z0-9]+)", url)
    if m:
        return _spf_playlist(m.group(1))
    return []


_LINK_RE = re.compile(r"^(?:https?://)?(?:[\w-]+\.)*(?:youtube\.com|youtu\.be|spotify\.com|open\.spotify\.com)(?:/|$|\?)", re.I)


def is_media_link(text: str) -> bool:
    """True when the search text is a YouTube / Spotify link rather than a query."""
    return bool(_LINK_RE.match(text.strip()))


# ---------------------------------------------------------------------------
# Combined search
# ---------------------------------------------------------------------------

def search_all(query: str, limit: int = 15) -> list[dict]:
    """Search both sources plus YouTube videos, merge, dedupe by normalized
    title+artist. Spotify/YTM songs win over videos on ties."""
    yt_results = search_ytmusic(query, limit=limit)
    sp_results = _spf_search(query, limit=limit)
    video_results = search_ytmusic_videos(query, limit=max(4, limit // 2))

    merged: dict[tuple[str, str], TrackResult] = {}
    order: list[tuple[str, str]] = []
    for tr in [*sp_results, *yt_results, *video_results]:
        key = (norm(tr.title), norm(tr.artist))
        if key in merged:
            continue  # earlier sources preferred
        merged[key] = tr
        order.append(key)
    return [merged[k].to_dict() for k in order[:limit * 2]]
