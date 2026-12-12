"""MusicBrainz integration: resolve a track to a release, build Picard-style
tags, fetch cover art, and write vorbis comments into opus files.

Talks to the WS/2 JSON API directly (musicbrainzngs 0.7.x's parser silently
drops media/tracks). Respects the 1 req/s rate limit with a global lock and
retries on 429/503.
"""

import io
import re
import threading
import time

import requests
from mutagen.oggopus import OggOpus

from .config import ACOUSTID_API_KEY, MB_EMAIL

try:
    import acoustid
except ImportError:
    acoustid = None

MB_BASE = "https://musicbrainz.org/ws/2"
_HEADERS = {
    "User-Agent": f"omnisongscraper/1.0 ( {MB_EMAIL} )",
    "Accept": "application/json",
}

_mb_lock = threading.Lock()
_last_mb_request = 0.0

# Score thresholds: auto-tag if best >= AUTO_SCORE and margin >= AUTO_MARGIN
AUTO_SCORE = 90
AUTO_MARGIN = 15


def _mb_call(fn, *args, **kwargs):
    """Serialize + rate-limit MusicBrainz calls, retrying on 503/429."""
    global _last_mb_request
    for attempt in range(3):
        with _mb_lock:
            wait = 1.0 - (time.time() - _last_mb_request)
            if wait > 0:
                time.sleep(wait)
            try:
                result = fn(*args, **kwargs)
                _last_mb_request = time.time()
                return result
            except requests.HTTPError as e:
                if e.response.status_code in (429, 503) and attempt < 2:
                    print(f"[MB] {e.response.status_code} throttled, retrying in {(attempt + 1) * 5}s", flush=True)
                    time.sleep((attempt + 1) * 5)
                    continue
                raise
            except Exception:
                raise


def _get(path: str, params: dict) -> dict:
    resp = requests.get(f"{MB_BASE}/{path}", params=params, headers=_HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.json()


def search_recordings(query: str, limit: int = 15) -> dict:
    return _mb_call(_get, "recording", {"query": query, "limit": limit, "fmt": "json"})


def search_artists(query: str, limit: int = 5) -> dict:
    return _mb_call(_get, "artist", {"query": query, "limit": limit, "fmt": "json"})


def browse_releases(artist_mbid: str, limit: int = 100) -> dict:
    return _mb_call(
        _get, "release",
        {"artist": artist_mbid, "limit": limit, "fmt": "json"},
    )


def get_release(release_id: str, includes: list[str]) -> dict:
    return _mb_call(
        _get, f"release/{release_id}",
        {"inc": "+".join(includes), "fmt": "json"},
    )


def get_release_group(release_group_id: str) -> dict:
    return _mb_call(
        _get, f"release-group/{release_group_id}",
        {"inc": "genres", "fmt": "json"},
    )


def get_recording(recording_id: str, includes: list[str]) -> dict:
    return _mb_call(
        _get, f"recording/{recording_id}",
        {"inc": "+".join(includes), "fmt": "json"},
    )


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _iso_date(d) -> str:
    """Normalize a date value to an ISO string (2015-08-21).

    AcoustID's raw JSON carries dates as {"year", "month", "day"} objects,
    unlike MusicBrainz WS2 which uses plain strings.
    """
    if not isinstance(d, dict):
        return d or ""
    try:
        y, m, day = (int(d.get(k) or 0) for k in ("year", "month", "day"))
    except (TypeError, ValueError):
        return ""
    if not y:
        return ""
    if m and day:
        return f"{y:04d}-{m:02d}-{day:02d}"
    if m:
        return f"{y:04d}-{m:02d}"
    return str(y)


def _escape(s: str) -> str:
    return s.replace('"', "")


def _artist_credit_str(ac) -> str:
    """Join a MusicBrainz artist-credit list."""
    parts = []
    for e in ac or []:
        if isinstance(e, str):
            parts.append(e)
        elif isinstance(e, dict):
            inner = e.get("artist") if isinstance(e.get("artist"), dict) else e
            parts.append((inner.get("name") or "") + (e.get("joinphrase") or ""))
    return "".join(parts)


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def _media_score(release: dict, source_album: str | None) -> int:
    score = 0
    status = (release.get("status") or "").lower()
    if status == "official":
        score += 5
    formats = [m.get("format", "") or "" for m in release.get("media") or []]
    joined = " ".join(formats).lower()
    if source_album and any(f in joined for f in ("digital", "cd", "file")):
        score += 10
    return score


def _score_release(release: dict, source_album: str | None) -> int:
    s = _media_score(release, source_album)
    if source_album and _norm(release.get("title")) == _norm(source_album):
        s += 20
    return s


def _enrich_candidate(rel: dict, rec: dict, score: int, meta: dict) -> dict | None:
    """Verify a release has tracks and extract position/format details."""
    try:
        release = get_release(rel["id"], ["recordings", "media", "artist-credits"])
    except Exception:
        return None
    media = release.get("media") or []
    tracks = [t for m in media for t in (m.get("tracks") or [])]
    if not tracks:
        return None

    position = None
    src_tn = meta.get("track_number")
    if src_tn is not None:
        for t in tracks:
            if str(t.get("position") or "").strip() == str(src_tn).strip():
                position = int(t["position"])
                break
    return {
        "release_id": release.get("id") or rel["id"],
        "recording_id": rec["id"],
        "title": rec.get("title") or "",
        "artist": _artist_credit_str(release.get("artist-credit")) or _artist_credit_str(rec.get("artist-credit")),
        "album": release.get("title") or "",
        "date": release.get("date") or "",
        "status": release.get("status") or "",
        "format": media[0].get("format") or "",
        "track_count": len(tracks),
        "position": position,
        "score": score,
    }


def relaxed_search(source: dict) -> list[dict]:
    """Broader MB search for manual candidate picking when auto-resolve
    found nothing. Merges all strategies with loose thresholds; the user
    picks the entry to tag from.
    """
    title = source.get("title") or ""
    artist = source.get("artist") or ""
    album = source.get("album")
    meta = source

    candidates: list[dict] = []
    seen: set[tuple] = set()

    # 1. Search-based: title-only (loose) + artist+title exact
    recordings: dict[str, dict] = {}
    queries = []
    if title:
        queries.append(f'recording:"{_escape(title)}"')
    if title and artist:
        queries.append(f'artist:"{_escape(artist)}" AND recording:"{_escape(title)}"')
    for query in queries:
        try:
            data = search_recordings(query, limit=25)
        except Exception:
            continue
        for rec in data.get("recordings", []):
            recordings.setdefault(rec["id"], rec)

    n_title, n_artist = _norm(title), _norm(artist)
    scored: list[tuple[int, dict, dict]] = []
    for rec in recordings.values():
        rec_title = _norm(rec.get("title") or "")
        rec_artist = _norm(_artist_credit_str(rec.get("artist-credit")))
        base = 0
        if n_title and rec_title == n_title:
            base += 40
        elif n_title and rec_title and n_title in rec_title:
            base += 25
        elif n_title and rec_title and rec_title in n_title:
            base += 10
        if n_artist and rec_artist and (rec_artist == n_artist or n_artist in rec_artist):
            base += 30
        elif n_artist and rec_artist and rec_artist in n_artist:
            base += 10
        if base < 10:
            continue
        releases = rec.get("releases") or rec.get("release-list") or []
        if not releases:
            continue
        best_rel, best_s = None, base
        for rel in releases:
            rs = base + _score_release(rel, album)
            if rs > best_s:
                best_rel, best_s = rel, rs
        if best_rel:
            scored.append((best_s, best_rel, rec))

    for score, rel, rec in sorted(scored, key=lambda x: -x[0])[:8]:
        cand = _enrich_candidate(rel, rec, score, meta)
        if cand:
            key = (cand["release_id"], cand["recording_id"])
            if key not in seen:
                seen.add(key)
                candidates.append(cand)

    # 2. Album browse fallback (all album tracks, no position bonus — the
    #    human decides; MB occasionally mangles tracklists when throttled)
    if album and artist and not candidates:
        for cand in _album_browse_candidates(artist, album, title, meta, position_bonus=False):
            key = (cand["release_id"], cand["recording_id"])
            if key not in seen:
                seen.add(key)
                candidates.append(cand)

    # 3. Artist browse fallback
    if artist and title and not candidates:
        for cand in _artist_browse_candidates(artist, title, meta):
            key = (cand["release_id"], cand["recording_id"])
            if key not in seen:
                seen.add(key)
                candidates.append(cand)

    return sorted(candidates, key=lambda c: -c["score"])[:10]


def _artist_mbid(artist: str) -> str | None:
    """Resolve an artist name to an MBID via artist search."""
    try:
        data = search_artists(f'artist:"{_escape(artist)}"')
    except Exception:
        return None
    n_artist = _norm(artist)
    for a in data.get("artists", []):
        if n_artist and _norm(a.get("name")) == n_artist:
            return a["id"]
    return None


def _flatten_release_tracks(release: dict) -> list[dict]:
    return [t for m in release.get("media") or [] for t in (m.get("tracks") or [])]


_caa_cache: dict[str, bool] = {}


def _has_cover_art(release_id: str) -> bool:
    """Whether coverartarchive has front art for a release (cached)."""
    if release_id not in _caa_cache:
        try:
            resp = requests.get(
                f"https://coverartarchive.org/release/{release_id}/front",
                timeout=10, stream=True,
                headers={"User-Agent": "omnisongscraper/1.0"},
            )
            _caa_cache[release_id] = resp.status_code == 200
            resp.close()
        except Exception:
            _caa_cache[release_id] = False
    return _caa_cache[release_id]


def _album_browse_candidates(artist: str, album: str, title: str, meta: dict,
                             position_bonus: bool = True) -> list[dict]:
    """Browse the artist's releases, find the album, return per-track candidates.

    position_bonus=False for manual searching: the +50 position bonus trusts
    the release tracklist, which MB occasionally returns mangled during
    degraded responses — acceptable for auto-tagging (threshold-guarded) but
    not for ordering a human picker.
    """
    mbid = _artist_mbid(artist)
    if not mbid:
        return []
    try:
        data = browse_releases(mbid)
    except Exception as e:
        print(f"[MB] release browse failed: {e}", flush=True)
        return []

    n_album = _norm(album)
    matches = [r for r in data.get("releases", []) if _norm(r.get("title")) == n_album]
    if not matches:
        return []

    def rank(r):
        s = 0
        if (r.get("status") or "").lower() == "official":
            s += 5
        if meta.get("year") and r.get("date", "").startswith(str(meta["year"])):
            s += 5
        return s

    # MB often carries several releases with the same album title (reissues,
    # duplicates, empty placeholders) — try them in rank order until one
    # actually has tracks.
    release, tracks = None, []
    for release_meta in sorted(matches, key=rank, reverse=True):
        try:
            candidate_release = get_release(release_meta["id"], ["recordings", "media", "artist-credits"])
        except Exception as e:
            print(f"[MB] release fetch failed: {e}", flush=True)
            continue
        candidate_tracks = _flatten_release_tracks(candidate_release)
        if candidate_tracks:
            release, tracks = candidate_release, candidate_tracks
            break
    if release is None or not tracks:
        return []

    # Prefer a sibling release that actually has cover art on CAA.
    art_release_id = release["id"]
    if not _has_cover_art(art_release_id):
        for m in matches:
            if m["id"] != art_release_id and _has_cover_art(m["id"]):
                art_release_id = m["id"]
                break

    n_title = _norm(title)
    src_tn = meta.get("track_number")
    candidates = []
    for t in tracks:
        rec = t.get("recording") or {}
        rec_title = rec.get("title") or ""
        score = 30 + 20  # artist + album
        if _norm(rec_title) == n_title:
            score += 40
        elif n_title and n_title in _norm(rec_title):
            score += 25
        if position_bonus and src_tn is not None and str(t.get("position") or "").strip() == str(src_tn).strip():
            # Album + artist + exact position is a decisive match (same
            # heuristic Picard uses) — well above the auto threshold.
            score += 50
        if score < 45:
            continue
        candidates.append({
            "release_id": art_release_id,
            "recording_id": rec.get("id") or t.get("id"),
            "title": rec_title or t.get("title") or "",
            "artist": _artist_credit_str(release.get("artist-credit")) or _artist_credit_str(rec.get("artist-credit")),
            "album": release.get("title") or "",
            "date": release.get("date") or "",
            "status": release.get("status") or "",
            "format": (release.get("media") or [{}])[0].get("format") or "",
            "track_count": len(tracks),
            "position": t.get("position"),
            "score": score,
        })
    return candidates


def _artist_browse_candidates(artist: str, title: str, meta: dict) -> list[dict]:
    """Search recordings by title, client-filter by artist name.

    (Browse recordings can't include releases — the `release-list` key only
    exists on search responses' `releases`.)
    """
    n_title = _norm(title)
    n_artist = _norm(artist)
    try:
        data = search_recordings(f'recording:"{_escape(title)}"', limit=50)
    except Exception as e:
        print(f"[MB] recording search failed: {e}", flush=True)
        return []
    candidates = []
    for rec in data.get("recordings", []):
        if _norm(rec.get("title") or "") != n_title:
            continue
        rec_artist = _norm(_artist_credit_str(rec.get("artist-credit")))
        if not (rec_artist == n_artist or n_artist in rec_artist):
            continue
        rels = rec.get("releases") or rec.get("release-list") or []
        for rel in rels[:3]:
            cand = _enrich_candidate(rel, rec, 40 + 30 + _score_release(rel, meta.get("album")), meta)
            if cand:
                candidates.append(cand)
    return candidates


def acoustid_resolve(opus_path) -> dict:
    """Resolve a downloaded opus via AcoustID fingerprint lookup.

    Returns {"chosen": candidate|None, "candidates": [candidate, ...]} in the
    same shape as resolve_track, so the caller can use it as a first pass and
    fall back to the heuristic MB search when it finds nothing.

    Requires a configured AcoustID API key (config.toml [acoustid] api_key)
    and pyacoustid + chromaprint/fpcalc. Auto-tags on a clear fingerprint
    winner (score >= 90 with >= 15 margin on the 0-100 scale); otherwise the
    candidates are presented to the user via the existing MB picker.
    """
    if acoustid is None or not ACOUSTID_API_KEY:
        return {"chosen": None, "candidates": []}
    try:
        data = acoustid.match(
            ACOUSTID_API_KEY, str(opus_path),
            meta=["recordings", "releases"], parse=False)
    except Exception as e:
        print(f"[acoustid] lookup failed: {e}", flush=True)
        return {"chosen": None, "candidates": []}

    if (data or {}).get("status") != "ok":
        print(f"[acoustid] API error: {data.get('error')}", flush=True)
        return {"chosen": None, "candidates": []}

    candidates: list[dict] = []
    seen: set[tuple] = set()
    for res in (data.get("results") or [])[:8]:
        try:
            score = int(round(float(res.get("score") or 0) * 100))
        except (TypeError, ValueError):
            continue
        recs = res.get("recordings") or []
        if not recs:
            continue
        rec = recs[0]
        rec_id = rec.get("id") or res.get("id")
        if not rec_id:
            continue
        rec_title = rec.get("title") or ""
        artist = ", ".join(
            a.get("name", "") for a in rec.get("artists") or []
            if a.get("name") and a["name"].lower() not in ("[unknown]", "unknown")
        )
        for rel in (rec.get("releases") or [])[:5]:
            rel_id = rel.get("id")
            if not rel_id:
                continue
            key = (rel_id, rec_id)
            if key in seen:
                continue
            seen.add(key)
            mediums = rel.get("mediums") or []
            fmt = mediums[0].get("format") if mediums else ""
            candidates.append({
                "release_id": rel_id,
                "recording_id": rec_id,
                "title": rec_title,
                "artist": artist,
                "album": rel.get("title") or "",
                "date": _iso_date(rel.get("date")),
                "status": "",
                "format": fmt or "",
                "track_count": int(rel.get("medium-count") or 0),
                "position": None,
                "score": score,
            })

    if not candidates:
        return {"chosen": None, "candidates": []}

    candidates.sort(key=lambda c: -c["score"])
    scores = [c["score"] for c in candidates]
    top = candidates[0]
    second = scores[1] if len(scores) > 1 else -1
    chosen = top if (top["score"] >= AUTO_SCORE and top["score"] - second >= AUTO_MARGIN) else None
    return {"chosen": chosen, "candidates": candidates}


def resolve_track(meta: dict) -> dict:
    """Search MusicBrainz for a track.

    meta: {title, artist, album, track_number, album_artist, year}
    Returns {"chosen": candidate|None, "candidates": [candidate, ...]}.
    Candidate = {release_id, recording_id, title, artist, album, date,
                 status, format, track_count, position, score}
    """
    title, artist = meta.get("title") or "", meta.get("artist") or ""
    album = meta.get("album")

    # Multiple query strategies: titles on MB may differ in language from the
    # source (e.g. Japanese vs romanized), so album/artist-based queries are
    # essential fallbacks.
    queries = []
    if title and artist:
        queries.append(f'artist:"{_escape(artist)}" AND recording:"{_escape(title)}"')
    if artist and album:
        queries.append(f'artist:"{_escape(artist)}" AND release:"{_escape(album)}"')
    if title:
        queries.append(f'recording:"{_escape(title)}"')

    recordings: dict[str, dict] = {}
    for query in queries:
        try:
            data = search_recordings(query)
        except Exception as e:
            print(f"[MB] search failed: {e}", flush=True)
            continue
        for rec in data.get("recordings", []):
            recordings.setdefault(rec["id"], rec)

    scored: list[tuple[int, dict, dict]] = []  # (score, release, recording)
    n_title = _norm(title)
    n_artist = _norm(artist)
    for rec in recordings.values():
        rec_title, rec_artist = rec.get("title") or "", _norm(_artist_credit_str(rec.get("artist-credit")))
        base = 0
        if _norm(rec_title) == n_title:
            base += 40
        elif n_title and n_title in _norm(rec_title):
            base += 25
        if n_artist and rec_artist == n_artist:
            base += 30
        elif n_artist and (n_artist in rec_artist or rec_artist in n_artist):
            base += 15
        if base < 25:
            continue
        releases = rec.get("releases") or rec.get("release-list") or []
        if not releases:
            continue
        best_release, best_score = None, base
        for rel in releases:
            rs = base + _score_release(rel, album)
            if rs > best_score:
                best_release, best_score = rel, rs
        if best_release:
            scored.append((best_score, best_release, rec))

    # Enrich the top candidates with real release details (verify the release
    # actually has tracks — MB's index sometimes surfaces empty releases).
    candidates: list[dict] = []
    for score, rel, rec in sorted(scored, key=lambda x: -x[0])[:6]:
        cand = _enrich_candidate(rel, rec, score, meta)
        if cand:
            candidates.append(cand)

    # Fallbacks: MB search can't match titles that differ in language from the
    # source (e.g. Japanese vs romanized). Browse the artist's releases and
    # match the album client-side, then match position within the album.
    # Album browse runs even when search found something: the +50 position
    # match outranks search hits (e.g. a standalone single) so album imports
    # auto-tag the actual album track instead of a single release.
    if artist and album:
        seen = {(c["release_id"], c["recording_id"]) for c in candidates}
        for cand in _album_browse_candidates(artist, album, title, meta):
            key = (cand["release_id"], cand["recording_id"])
            if key not in seen:
                seen.add(key)
                candidates.append(cand)
    if not candidates and artist and title:
        candidates = _artist_browse_candidates(artist, title, meta)

    if not candidates:
        return {"chosen": None, "candidates": []}

    chosen = None
    top = max(candidates, key=lambda c: c["score"])
    sorted_scores = sorted((c["score"] for c in candidates), reverse=True)
    second = sorted_scores[1] if len(sorted_scores) > 1 else -1
    if top["score"] >= AUTO_SCORE and top["score"] - second >= AUTO_MARGIN:
        chosen = top
    return {"chosen": chosen, "candidates": candidates}


# ---------------------------------------------------------------------------
# Release details → tags
# ---------------------------------------------------------------------------

def _find_track_in_release(release: dict, position: int | None, title: str,
                           recording_id: str | None = None):
    """Return (track, medium, index_within_medium).

    Priority: exact recording id (an explicit/auto candidate pick — this must
    win, the source position is only a hint and is often wrong), then source
    position, then title.
    """
    if recording_id:
        for medium in release.get("media") or []:
            for i, track in enumerate(medium.get("tracks") or [], start=1):
                if (track.get("recording") or {}).get("id") == recording_id:
                    return track, medium, i
    n_title = _norm(title)
    for medium in release.get("media") or []:
        for i, track in enumerate(medium.get("tracks") or [], start=1):
            if position is not None and str(track.get("position") or "").strip() == str(position):
                return track, medium, i
    for medium in release.get("media") or []:
        for i, track in enumerate(medium.get("tracks") or [], start=1):
            t = (track.get("recording") or {}).get("title") or ""
            if n_title and n_title == _norm(t):
                return track, medium, i
    return None, None, None


def fetch_tags(candidate: dict, source: dict) -> dict:
    """Fetch full release info for a candidate and build the vorbis tag dict.

    Returns {tags: {...}, cover_url: str|None} — cover_url is the
    coverartarchive front image, caller should fall back to source cover.
    """
    rid = candidate["release_id"]
    try:
        release = get_release(rid, ["recordings", "artist-credits", "labels", "media", "release-groups"])
    except Exception as e:
        print(f"[MB] release fetch failed: {e}", flush=True)
        raise RuntimeError(f"MusicBrainz release fetch failed: {e}")

    position = source.get("track_number")
    title = source.get("title") or candidate.get("title") or ""
    track, medium, idx = _find_track_in_release(
        release, position, title, candidate.get("recording_id"))
    if track is None and release.get("media"):
        medium = release["media"][0]
        track = (medium.get("tracks") or [None])[0]
        idx = 1

    recording = (track or {}).get("recording") or {}
    rg = release.get("release-group") or {}

    albumartist = _artist_credit_str(release.get("artist-credit"))
    albumartist_ids = [e.get("artist", {}).get("id")
                       for e in release.get("artist-credit") or []
                       if isinstance(e, dict) and e.get("artist", {}).get("id")]

    t_ac = (track or {}).get("artist-credit") or release.get("artist-credit")
    artist = _artist_credit_str(t_ac)
    artist_ids = [e.get("artist", {}).get("id")
                  for e in t_ac if isinstance(e, dict) and e.get("artist", {}).get("id")]

    label_info = release.get("label-info") or []
    label = label_info[0].get("label", {}).get("name") if label_info else None
    catno = label_info[0].get("catalog-number") if label_info else None

    genre_list: list[str] = []
    rg_type: list[str] = []
    rg_secondary: list[str] = []
    rg_first_date = rg.get("first-release-date") or release.get("date") or ""
    if rg.get("id"):
        try:
            rgrg = get_release_group(rg["id"])
            genre_list = [g["name"] for g in rgrg.get("genres", [])]
            if rgrg.get("primary-type"):
                rg_type = [rgrg["primary-type"]]
            rg_secondary = [s["name"] for s in rgrg.get("secondary-types", [])]
        except Exception:
            pass

    isrc: str | None = None
    if recording.get("id"):
        try:
            rec = get_recording(recording["id"], ["isrcs"])
            isrcs = rec.get("isrcs") or []
            if isrcs:
                isrc = isrcs[0].get("isrc")
        except Exception:
            pass

    media_list = release.get("media") or []
    format_name = medium.get("format") if medium else (media_list[0].get("format") if media_list else "")
    tracktotal = str(len(medium.get("tracks") or [])) if medium else ""
    disctotal = str(len(media_list)) if len(media_list) > 1 else ""
    discnumber = str(medium.get("position")) if medium and len(media_list) > 1 else ""
    tracknumber = str(track.get("position") if track else (idx or ""))

    tr = release.get("text-representation") or {}
    tags = {
        "title": recording.get("title") or title,
        "artist": artist or albumartist or "Unknown Artist",
        "album": release.get("title") or "Unknown Album",
        "albumartist": albumartist or "Unknown Artist",
        "artist_credit": artist or albumartist,
        "albumartist_credit": albumartist,
        "tracknumber": tracknumber.zfill(2) if tracknumber.isdigit() else tracknumber,
        "tracktotal": tracktotal,
        "discnumber": discnumber,
        "disctotal": disctotal,
        "date": release.get("date") or rg_first_date,
        "originaldate": rg_first_date,
        "genre": genre_list,
        "label": label or "",
        "catalognumber": catno or "",
        "barcode": release.get("barcode") or "",
        "asin": release.get("asin") or "",
        "language": tr.get("language") or "",
        "script": tr.get("script") or "",
        "media": format_name or "",
        "releasestatus": release.get("status") or "",
        "releasetype": " ".join(rg_type + rg_secondary),
        "releasecountry": release.get("country") or "",
        "musicbrainz_trackid": recording.get("id") or "",
        "musicbrainz_releasetrackid": (track or {}).get("id") or "",
        "musicbrainz_albumid": release.get("id") or "",
        "musicbrainz_albumartistid": albumartist_ids,
        "musicbrainz_artistid": (artist_ids[0] if artist_ids else ""),
        "musicbrainz_releasegroupid": rg.get("id") or "",
        "musicbrainz_workid": (recording.get("work-ids") or [{}])[0].get("id") if recording.get("work-ids") else "",
    }
    if isrc:
        tags["isrc"] = isrc

    cover_url = f"https://coverartarchive.org/release/{rid}/front"
    return {"tags": tags, "cover_url": cover_url}


def source_fallback_tags(source: dict) -> dict:
    """Tags straight from the source metadata when MB is skipped/unmatched.

    albumartist is the PRIMARY artist — features must never become the
    albumartist (Spotify's internal API lists them in album artists).
    """
    tn = source.get("track_number") or ""
    tracknumber = str(tn).zfill(2) if isinstance(tn, int) else str(tn)
    artists = source.get("artists") or []
    album_artist = source.get("album_artist")
    if not album_artist:
        album_artist = artists[0] if artists else (source.get("artist") or "").split(",")[0].strip()
    if not album_artist:
        album_artist = "Unknown Artist"
    return {
        "title": source.get("title") or "Unknown",
        "artist": source.get("artist") or album_artist,
        "albumartist": album_artist,
        "album": source.get("album") or "Unknown Album",
        "tracknumber": tracknumber,
        "date": source.get("year") or "",
        "originaldate": source.get("year") or "",
        "year": source.get("year") or "",
        "genre": [],
        "comment": source.get("url") or "",
        "woas": source.get("url") if source.get("source") == "spotify" else "",
        "unmatched": "1",
    }


# ---------------------------------------------------------------------------
# Cover + writing
# ---------------------------------------------------------------------------

def _fetch_image(url: str, timeout: int = 20) -> bytes | None:
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": "omnisongscraper/1.0"})
        if resp.status_code == 200 and resp.content:
            return resp.content
    except Exception:
        pass
    return None


def _square_crop(data: bytes) -> bytes | None:
    """Center-crop to a square and resize to 500x500 JPEG."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data))
        img = img.convert("RGB")
        w, h = img.size
        side = min(w, h)
        img = img.crop(((w - side) // 2, (h - side) // 2, (w + side) // 2, (h + side) // 2))
        img = img.resize((500, 500), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=90)
        return buf.getvalue()
    except Exception:
        return None


def fetch_cover(mb_cover_url: str | None, fallback_url: str | None) -> bytes | None:
    """MB cover art first, source thumbnail (square-cropped) as fallback."""
    if mb_cover_url:
        data = _fetch_image(mb_cover_url)
        if data:
            return data
    if fallback_url:
        data = _fetch_image(fallback_url)
        return _square_crop(data) if data else None
    return None


def write_tags(opus_path, tags: dict, cover: bytes | None) -> None:
    """Write vorbis tags into an opus file.

    Cover art is intentionally NOT embedded: the library stores covers only as
    ``cover.jpg``/``cover.N.jpg`` files (written by library.import_opus), and
    the existing library has no embedded art. ``cover`` is accepted for API
    compatibility but ignored here.
    """
    audio = OggOpus(opus_path)
    audio.clear()

    def setv(key: str, value):
        if value in (None, ""):
            return
        if isinstance(value, list):
            vals = [str(v) for v in value if str(v).strip()]
            if vals:
                audio[key] = vals
        else:
            audio[key] = [str(value)]

    for key, value in tags.items():
        setv(key, value)

    src_url = tags.get("comment") or tags.get("woas")
    if src_url:
        setv("comment", src_url)

    audio.save()
