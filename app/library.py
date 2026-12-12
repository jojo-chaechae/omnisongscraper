"""Library filesystem operations: portable-safe naming, atomic moves,
conflict detection.

Schema: library/(albumartist)/(album)/(NN) title.opus + cover.jpg
"""

import os
import re
import shutil
import tempfile
from pathlib import Path

from mutagen.oggopus import OggOpus

from . import artists
from .config import LIBRARY_DIR

_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_TRAIL = re.compile(r"[. ]+$")
_SPACES = re.compile(r"\s+")

_folder_map: dict | None = None


def _get_folder_map() -> dict:
    global _folder_map
    if _folder_map is None:
        _folder_map = artists.build_folder_map(LIBRARY_DIR)
    return _folder_map


def invalidate_folder_map() -> None:
    global _folder_map
    _folder_map = None


def sanitize(name: str, fallback: str = "Unknown") -> str:
    """Portable-safe component name (works on WebDAV/Android/FAT)."""
    name = _SPACES.sub(" ", _FORBIDDEN.sub("", name or "")).strip()
    name = _TRAIL.sub("", name)
    return name or fallback


def pad_track(value) -> str:
    s = str(value or "")
    if s.isdigit():
        return s.zfill(2)
    return s


def _scalar(v):
    """Collapse a list value to its first scalar.

    conform_tags stores every tag as a list (genres, multi-values); name/path
    fields are single-element lists, so take the first scalar.
    """
    if isinstance(v, (list, tuple)):
        return v[0] if v else None
    return v


def tags_to_path(tags: dict) -> Path:
    """Compute the destination path for a tagged track.

    The albumartist folder uses the folded/canonical artist name (see
    ``artists``): collab credits map to their main artist and per-MBID majority
    spellings are reused, so new imports land in existing artist folders.
    """
    raw_aa = _scalar(tags.get("albumartist")) or ""
    mbids = [str(x) for x in _as_mbid_list(tags.get("musicbrainz_albumartistid"))]
    albumartist = sanitize(
        artists.artist_folder(raw_aa, mbids, _get_folder_map()), "Unknown Artist")
    album = sanitize(_scalar(tags.get("album")), "Unknown Album")
    title = sanitize(_scalar(tags.get("title")), "Untitled")
    track = pad_track(_scalar(tags.get("tracknumber")))
    name = f"{track} {title}.opus" if track else f"{title}.opus"
    return LIBRARY_DIR / albumartist / album / name


def _as_mbid_list(v):
    if isinstance(v, (list, tuple)):
        return [x for x in v if x]
    if v:
        # read_tags() joins multi-value tags with "; " — split them back so the
        # collab-vs-sole MBID count survives.
        return [x.strip() for x in re.split(r"[;,]", str(v)) if x.strip()]
    return []


def read_tags(path: Path) -> dict:
    """Read a track's vorbis tags as plain dict (lists joined)."""
    audio = OggOpus(path)
    out = {}
    for key, values in audio.items():
        out[key] = "; ".join(str(v) for v in values)
    return out


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def find_existing(tags: dict) -> list[Path]:
    """Find library tracks that already represent this song.

    Matchers (normalized, albumartist folded via the artist-folder rule so
    collab/name-variant credits match): exact title+artist/albumartist, or
    identical albumartist+album+tracknumber (catches language-mismatched
    titles, e.g. うっせぇわ vs Usseewa — MB tags may differ from the existing
    file).
    """
    mbids = [str(x) for x in _as_mbid_list(tags.get("musicbrainz_albumartistid"))]
    albumartist = _norm(artists.artist_folder(
        _scalar(tags.get("albumartist")) or "", mbids, _get_folder_map()))
    title = _norm(_scalar(tags.get("title")))
    artist = _norm(_scalar(tags.get("artist")))
    album = _norm(_scalar(tags.get("album")))
    track = _norm(_scalar(tags.get("tracknumber")))
    hits = []
    for f in LIBRARY_DIR.rglob("*.opus"):
        try:
            t = read_tags(f)
        except Exception:
            continue
        t_title = _norm(t.get("title"))
        if not t_title:
            continue
        matched = False
        if title and t_title == title:
            t_artist = _norm(t.get("artist"))
            t_albumartist = _norm(artists.folder_artist(
                t.get("albumartist") or "",
                [str(x) for x in _as_mbid_list(t.get("musicbrainz_albumartistid"))]))
            if (t_artist and artist and t_artist == artist) or \
               (t_albumartist and (artist == t_albumartist or albumartist == t_albumartist)):
                matched = True
        elif track and album and albumartist:
            if (_norm(t.get("tracknumber")) == track and
                    _norm(t.get("album")) == album and
                    _norm(artists.folder_artist(
                        t.get("albumartist") or "",
                        [str(x) for x in _as_mbid_list(t.get("musicbrainz_albumartistid"))])) == albumartist):
                matched = True
        if matched:
            hits.append(f)
    return hits


def import_opus(opus_path: Path, tags: dict, cover: bytes | None,
                job_label: str) -> tuple[Path, str]:
    """Move a staged opus into the library. Raises FileExistsError on conflict.

    Returns (dest, action) with action in ("imported", "replaced").
    Writes the album cover atomically (deduped) before the file lands.
    """
    dest = tags_to_path(tags)
    album_dir = dest.parent
    album_dir.mkdir(parents=True, exist_ok=True)

    if cover is not None:
        _write_cover(album_dir, cover)

    if dest.exists():
        raise FileExistsError(str(dest))

    # Copy to a temp name in the target dir, then atomic rename (same FS).
    _atomic_install(opus_path, dest, job_label)
    invalidate_folder_map()
    return dest, "imported"


def _write_cover(album_dir: Path, cover: bytes) -> None:
    """Write cover art, deduped against existing jpgs in the album dir.

    - Matches an existing jpg byte-for-byte → skip (no write).
    - No match → cover.jpg if free, else the first free cover.N.jpg slot.
    """
    existing = sorted(album_dir.glob("*.jpg"))
    for path in existing:
        try:
            if path.read_bytes() == cover:
                return
        except OSError:
            continue

    target = album_dir / "cover.jpg"
    if target.exists():
        n = 1
        while (album_dir / f"cover.{n}.jpg").exists():
            n += 1
        target = album_dir / f"cover.{n}.jpg"
    _atomic_write(target, cover)


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cover-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_install(src: Path, dest: Path, job_label: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{job_label}-", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
