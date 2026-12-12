"""omnisongscraper — FastAPI app + asyncio job queue.

Search → preview → import jobs. Each track runs through
download → MusicBrainz resolve → tag → import, pausing for user
resolution on ambiguous MB matches and file conflicts.
"""

import asyncio
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import conform, download, library, search as search_mod, tagging
from .config import PORT, HOST, MAX_CONCURRENT, PROJECT_ROOT, LIBRARY_DIR
from .preview import (
    PreviewUnavailable,
    audio_response,
    cached_preview,
    resolve_stream_url,
    validate_stream,
    warm_preview,
)

app = FastAPI(title="omnisongscraper")


@app.middleware("http")
async def no_cache(request, call_next):
    """Force revalidation so browsers never serve stale HTML/JS after an update.

    Preview audio is the exception: it's a complete cached file that the
    browser should keep, otherwise every seek would refetch ranges.
    """
    response = await call_next(request)
    if not request.url.path.startswith("/api/preview"):
        response.headers["Cache-Control"] = "no-cache"
    return response

STATIC = PROJECT_ROOT / "static"

# ---------------------------------------------------------------------------
# Job model
# ---------------------------------------------------------------------------

TRACK_TERMINAL = {"done", "error", "skipped"}


@dataclass
class Track:
    id: str
    url: str
    source: dict = field(default_factory=dict)
    state: str = "queued"
    message: str = ""
    error: str | None = None
    mb_candidates: list = field(default_factory=list)
    mb_match: bool = False
    conflict: dict | None = None
    result: dict | None = None
    # runtime (not serialized)
    event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    decision: dict | None = field(default=None, repr=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "source": self.source,
            "state": self.state,
            "message": self.message,
            "error": self.error,
            "mb_candidates": self.mb_candidates,
            "mb_match": self.mb_match,
            "conflict": self.conflict,
            "result": self.result,
        }


@dataclass
class Job:
    id: int
    name: str
    tracks: list = field(default_factory=list)
    state: str = "queued"
    created_at: float = field(default_factory=time.time)
    # Auto-decision for tracks with no MB match: "source" | "skip" | None
    fallback_policy: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "created_at": self.created_at,
            "fallback_policy": self.fallback_policy,
            "tracks": [t.to_dict() for t in self.tracks],
        }


jobs: dict[int, Job] = {}
_next_id = 1
_jobs_lock = asyncio.Lock()
_sem = asyncio.Semaphore(MAX_CONCURRENT)


def _job_summary(job: Job) -> dict:
    states = [t.state for t in job.tracks]
    done = sum(s in TRACK_TERMINAL for s in states)
    return {**job.to_dict(), "done_count": done, "total": len(states)}


# ---------------------------------------------------------------------------
# Track worker
# ---------------------------------------------------------------------------

async def _process_track(job_id: int, job: Job, track: Track) -> None:
    try:
        async with _sem:
            await _run_track(job, track)
    except asyncio.CancelledError:
        track.state = "error"
        track.error = "cancelled"
        raise
    except Exception as e:
        track.state = "error"
        track.error = str(e)
        track.message = "Failed"
        print(f"#{job_id} track {track.id} error: {e}", flush=True)


async def _run_track(job: Job, track: Track) -> None:
    staging = download.make_staging(job.id, track.id)
    opus: Path | None = None
    try:
        track.state = "downloading"
        track.message = "Downloading audio"
        opus = await asyncio.to_thread(download.download, track.url, staging, track.source)

        track.state = "tagging"
        track.message = "Resolving on MusicBrainz"
        # AcoustID fingerprint lookup first; fall back to heuristic search.
        resolution = await asyncio.to_thread(tagging.acoustid_resolve, opus)
        if not resolution["candidates"]:
            resolution = await asyncio.to_thread(tagging.resolve_track, track.source)
        candidates = resolution["candidates"]
        chosen = resolution["chosen"]
        track.mb_candidates = candidates

        if chosen is None:
            if candidates:
                track.event.clear()
                track.state = "awaiting_mb"
                track.message = "Ambiguous MusicBrainz match — pick a release"
                await track.event.wait()
                decision = track.decision or {}
                action = decision.get("action")
                if action == "mb":
                    chosen = decision.get("candidate")
                elif action == "skip":
                    track.state = "skipped"
                    track.message = "Skipped by user"
                    return
                else:  # "source"
                    chosen = None
                track.mb_candidates = candidates
            else:
                # MusicBrainz found nothing — require confirmation before
                # importing with untrusted source metadata, unless the user
                # already set a policy for the whole job.
                policy = job.fallback_policy
                if policy == "skip":
                    track.state = "skipped"
                    track.message = "Skipped (no MB match)"
                    return
                if policy != "source":
                    track.event.clear()
                    track.state = "awaiting_mb"
                    track.message = "No MusicBrainz match — confirm source metadata"
                    await track.event.wait()
                    decision = track.decision or {}
                    action = decision.get("action")
                    if action == "mb":
                        chosen = decision.get("candidate")
                    elif action == "skip":
                        track.state = "skipped"
                        track.message = "Skipped by user"
                        return
                    # "source" (or anything else) → proceed with source metadata

        if chosen:
            track.mb_match = True
            fetch = await asyncio.to_thread(tagging.fetch_tags, chosen, track.source)
            tags = fetch["tags"]
            mb_cover_url = fetch["cover_url"]
        else:
            track.mb_match = False
            tags = tagging.source_fallback_tags(track.source)
            mb_cover_url = None
            track.message = "No MusicBrainz match — using source metadata" if not candidates else "Using source metadata"

        src_url = track.source.get("url") or ""
        tags["comment"] = src_url

        # Conform: KEEP-set, HTML unescape, fullwidth→ASCII, year→date —
        # BEFORE writing tags or touching the library, so the file, its
        # filename, and conflict detection all use the same values.
        tags = conform.conform_tags(tags)

        cover = await asyncio.to_thread(
            tagging.fetch_cover, mb_cover_url, track.source.get("cover"))

        await asyncio.to_thread(tagging.write_tags, opus, tags, cover)

        track.state = "importing"
        track.message = "Importing into library"

        dest = library.tags_to_path(tags)
        existing = [p for p in await asyncio.to_thread(library.find_existing, tags)
                    if p != dest]
        conflict_path = dest if dest.exists() else (existing[0] if existing else None)

        if conflict_path:
            track.conflict = {
                "path": str(conflict_path),
                "dest": str(dest),
                "new_size": opus.stat().st_size if opus.exists() else 0,
                "existing": library.read_tags(conflict_path) if conflict_path.exists() else {},
            }
            track.event.clear()
            track.state = "awaiting_conflict"
            track.message = "Already in library — resolve conflict"
            await track.event.wait()
            decision = track.decision or {}
            action = decision.get("action", "keep")
            if action == "replace":
                conflict_path.unlink(missing_ok=True)
                dest, _ = await asyncio.to_thread(library.import_opus, opus, tags, cover, f"job{job.id}")
            elif action == "skip":
                track.state = "skipped"
                track.message = "Skipped by user"
                opus.unlink(missing_ok=True)
                return
            else:  # keep
                opus.unlink(missing_ok=True)
                track.state = "skipped"
                track.message = "Kept existing file"
                return
        else:
            dest, _ = await asyncio.to_thread(
                library.import_opus, opus, tags, cover, f"job{job.id}")

        track.state = "done"
        track.message = "Imported"
        track.result = {
            "path": str(dest.relative_to(LIBRARY_DIR)),
            "albumartist": tags.get("albumartist", ""),
            "album": tags.get("album", ""),
            "title": tags.get("title", ""),
            "tracknumber": tags.get("tracknumber", ""),
            "mb_match": track.mb_match,
        }
        print(f"#{job.id} track {track.id} done → {track.result['path']}", flush=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


async def _run_job(job: Job) -> None:
    job.state = "running"
    await asyncio.gather(*[_process_track(job.id, job, t) for t in job.tracks])
    job.state = "done"


def _create_job(name: str, tracks: list[Track]) -> Job:
    global _next_id
    job = Job(id=_next_id, name=name, tracks=tracks)
    _next_id += 1
    jobs[job.id] = job
    asyncio.get_event_loop().create_task(_run_job(job))
    return job


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


@app.get("/api/search")
async def api_search(q: str = "", limit: int = 15):
    q = q.strip()
    if not q:
        return {"results": []}
    if search_mod.is_media_link(q):
        # Pasted link: show the track / album / playlist it points to as
        # result cards so it can be previewed and imported like any search hit.
        try:
            tracks = await asyncio.to_thread(search_mod.resolve_url, q)
        except Exception:  # half-typed or dead link
            tracks = []
        if not tracks:
            return {"results": [], "message": "Couldn't read that link"}
        return {"results": [t.to_dict() for t in tracks]}
    results = await asyncio.to_thread(search_mod.search_all, q, limit)
    return {"results": results}


@app.get("/api/mb-search")
async def api_mb_search(title: str = "", artist: str = "", album: str = "",
                        track_number: str = "", year: str = ""):
    """Manual MusicBrainz search for the no-match resolution flow."""
    source = {"title": title, "artist": artist, "album": album or None,
              "track_number": int(track_number) if track_number.isdigit() else None,
              "year": year or None}
    if not source["title"]:
        raise HTTPException(400, "title required")
    candidates = await asyncio.to_thread(tagging.relaxed_search, source)
    return {"candidates": candidates}


@app.api_route("/api/preview", methods=["GET", "HEAD"])
async def api_preview(request: Request, url: str = "", title: str = "", artist: str = ""):
    """Serve the track's audio from the on-disk preview cache.

    The file is complete before the response starts, so it carries a real
    Content-Length and honours Range — that's what makes the player seekable.
    """
    url = url.strip()
    if not url:
        raise HTTPException(400, "url required")
    try:
        path = await asyncio.to_thread(cached_preview, url, title, artist)
    except PreviewUnavailable as e:
        raise HTTPException(404, str(e))
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "preview download timed out")
    return audio_response(path, request.headers.get("range"),
                          head=request.method == "HEAD")


@app.get("/api/preview-info")
async def api_preview_info(url: str = "", title: str = "", artist: str = ""):
    """Resolve + validate a preview stream without streaming it.

    Returns {ok, reason} so the UI can show why a preview is unavailable
    before the audio element even tries to load. When the stream is playable
    the audio is cached in the background so playback starts immediately.
    """
    url = url.strip()
    if not url:
        raise HTTPException(400, "url required")
    stream_url = await asyncio.to_thread(resolve_stream_url, url, title, artist)
    if not stream_url:
        return {"ok": False, "reason": "No matching YouTube Music video found"}
    # Start caching while validation runs — yt-dlp sits out a site-mandated
    # sleep before downloading, so overlapping the two calls is free latency.
    warm = asyncio.create_task(asyncio.to_thread(warm_preview, url, title, artist))
    err = await asyncio.to_thread(validate_stream, stream_url)
    if err:
        warm.cancel()
        return {"ok": False, "reason": f"Unavailable on YouTube: {err}"}
    return {"ok": True, "reason": ""}


@app.post("/api/import")
async def api_import(payload: dict):
    url = (payload.get("url") or "").strip()
    overrides = payload.get("overrides") or {}
    tracks_in = payload.get("tracks")
    if not url and not tracks_in:
        raise HTTPException(400, "provide 'url' or 'tracks'")

    if tracks_in:
        tracks = []
        for i, t in enumerate(tracks_in):
            tracks.append(Track(
                id=str(i + 1),
                url=t.get("url", ""),
                source=t,
            ))
        name = payload.get("name") or (tracks[0].source.get("title") if tracks else "Import")
    else:
        expanded = await asyncio.to_thread(search_mod.resolve_url, url)
        if not expanded:
            raise HTTPException(400, "Unsupported or unresolvable URL")
        tracks = []
        for i, tr in enumerate(expanded, start=1):
            src = tr.to_dict()
            src.update({k: v for k, v in overrides.items() if v is not None})
            tracks.append(Track(id=str(i), url=tr.url, source=src))
        single = len(tracks) == 1
        name = (tracks[0].source.get("title") if single
                else tracks[0].source.get("album") or tracks[0].source.get("title") or "Import")

    job = _create_job(name, tracks)
    return {"job_id": job.id}


@app.get("/api/jobs")
async def api_jobs():
    return {"jobs": [_job_summary(j) for j in sorted(jobs.values(), key=lambda j: j.id)]}


@app.get("/api/jobs/{job_id}")
async def api_job(job_id: int):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return _job_summary(job)


@app.post("/api/jobs/{job_id}/resolve")
async def api_resolve(job_id: int, payload: dict):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    track = next((t for t in job.tracks if t.id == str(payload.get("track_id"))), None)
    if not track:
        raise HTTPException(404, "track not found")
    if track.state not in ("awaiting_mb", "awaiting_conflict"):
        raise HTTPException(409, "track is not awaiting resolution")

    decision = payload.get("decision") or {}
    if track.state == "awaiting_mb":
        action = decision.get("action")
        if action == "mb":
            cand = decision.get("candidate")
            if not cand or not cand.get("release_id"):
                raise HTTPException(400, "candidate missing")
            track.decision = {"action": "mb", "candidate": cand}
        elif action in ("source", "skip"):
            track.decision = {"action": action}
            if decision.get("apply_all"):
                # Auto-apply this decision to every remaining track that
                # ends up without a MusicBrainz match — including ones
                # already paused waiting for confirmation.
                job.fallback_policy = action
                for other in job.tracks:
                    if (other.id != track.id
                            and other.state == "awaiting_mb"
                            and not other.mb_candidates
                            and other.decision is None):
                        other.decision = {"action": action}
                        other.event.set()
        else:
            raise HTTPException(400, "invalid action for mb resolution")
    else:
        action = decision.get("action")
        if action not in ("replace", "keep", "skip"):
            raise HTTPException(400, "invalid action for conflict resolution")
        track.decision = {"action": action}
        track.conflict = None

    track.event.set()
    return {"ok": True}


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    print(f"omnisongscraper listening on http://{HOST}:{PORT}")
    print(f"library: {LIBRARY_DIR}")
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
