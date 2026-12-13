# omnisongscraper — Agent Guide

## Overview

Web UI for the loop: **search → preview → import** songs into a portable
local music library. Sources: YouTube Music (ytmusicapi) and Spotify
(SpotipyFree — internal web API, no auth). Audio via yt-dlp / spotDL.
Every import is tagged through MusicBrainz (Picard-style vorbis comments,
written by mutagen — Picard itself is not used).

The library is a plain portable folder (used by Tauon / Symfonium via WebDAV /
MPD directly). **No database, no MPD integration, no m3u handling, no beets.**
Schema: `library/(albumartist)/(album)/(NN) title.opus` + `cover.jpg`.

The `albumartist` folder is **not** the raw tag. `artists.py` derives it:

1. **Collab folding** — a multi-artist albumartist credit (`Arcane & League of
   Legends`, `S3RL feat. Mixie Moon`, `beabadoobee with Clairo`) becomes the
   first/main artist (`Arcane`, `S3RL`, `beabadoobee`). Sole artists (incl.
   band names like `MYTH & ROID`, `Earth, Wind & Fire`) are kept verbatim.
   The collab-vs-sole decision uses the count of `musicbrainz_albumartistid`
   values, not string heuristics (so `MYTH & ROID` isn't mis-folded).
2. **Canonical name** — when the library already holds a folder for that
   artist's MBID, the most common spelling wins (majority → native-script →
   longest). This is what merges `IVE`/`아이브`, `TAEYANG`/`태양`, and keeps new
   imports landing in existing folders. The map is built from the library on
   first use and invalidated after each import.

Tags keep the raw Picard/MB credit — only the folder name folds. The library
has historically been Picard-tagged then reorganized with this same rule, so
files on disk carry raw credits (`Arcane & League of Legends`) inside folders
named for the main artist (`Arcane/`).

## Running

```bash
cd ~/Big_Store/Projects/omnisongscraper
./run.sh            # or: python3 -m app.main
```

`run.sh` uses `.venv/bin/python` if a project venv exists (prepends `.venv/bin`
to PATH so the venv's `yt-dlp`/`spotdl` are found by subprocesses), else the
system python.

Config in `config.toml` (port, library dir, spotdl creds path, concurrency,
cookies, JS runtime).

Extra runtime deps beyond `requirements.txt`:
- **AcoustID**: needs the `chromaprint`/`fpcalc` system lib (Arch: `chromaprint`,
  `python-pyacoustid`; Debian: `libchromaprint-tools` + `python3-pyacoustid`)
  and a free API key from https://acoustid.org/.
  The key is read from the `ACOUSTID_API_KEY` environment variable (falls back
  to `[acoustid] api_key` in config.toml). **Never commit the key**: keep
  `config.toml`'s `api_key` empty and put the real value in the gitignored
  `.env` file (copy `.env.example`). `run.sh` loads `.env` automatically.
  Empty key → AcoustID step disabled (heuristics only).

### Multi-machine (desktop + thinkpad via Tailscale)

Both machines share the library at `~/Big_Store/Music/library` (synced) and
the project at `~/Big_Store/Projects/omnisongscraper`. `~/Big_Store/Projects`
does not exist on the thinkpad by default — create it when setting up. The
thinkpad needs a venv (CachyOS is PEP 668 externally-managed):
`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt yt-dlp spotdl`.
Desktop installs packages system-wide; thinkpad uses the venv — `run.sh` picks
the right one automatically.

Per-machine `config.toml` deltas on the thinkpad:
- `cookies_from_browser = ""` + `cookies_file = "~/.config/omnisongscraper/cookies.txt"`
  (no logged-in browser there; file = Netscape dump, refreshed by running
  `yt-dlp --cookies-from-browser chromium --cookies out.txt <any-url>` on the desktop)
- `js_runtimes = "bun"` (no node/deno; bun installed user-space via
  `curl -fsSL https://bun.sh/install | bash`, no sudo needed)

Sync: `rsync -avz --checksum -e ssh --exclude .git --exclude .venv --exclude .cache ./ <thinkpad>:~/Big_Store/Projects/omnisongscraper/`.
Note: plain `rsync -a` may skip changed files here (mtime quirk) — always `--checksum`.
`ssh thinkpad` resolves via Tailscale (100.123.126.87); direct LAN port 22 is
firewalled and bare-hostname DNS/mDNS do not resolve.

## Architecture

```
static/            vanilla JS SPA (index.html, app.js, style.css)
app/
├── main.py        FastAPI + asyncio job queue + per-track state machine
├── search.py      YT Music + Spotify adapters → TrackResult; URL→tracklist
├── preview.py     yt-dlp audio proxy: cached to disk, served with Range
├── download.py    yt-dlp/spotdl → opus staging; 429 global backoff, 403 retries
├── tagging.py     AcoustID + MusicBrainz resolve/score, tag writer, cover art
├── conform.py     post-tag normalization: KEEP-set, HTML unescape
├── artists.py     artist-folder naming: collab folding + per-MBID canonical names
├── library.py     schema-safe naming, atomic moves, content-based dup detection
└── config.py      config.toml + spotdl credential access
```

## API

| Endpoint | Purpose |
|---|---|
| `GET /api/search?q=` | merged results: Spotify + YT Music songs + YouTube videos (deduped, spotify/ytmusic preferred) |
| `GET /api/preview?url=&title=&artist=` | audio for a track: downloaded to a cache dir, then served as a file with `Content-Length` + `Range` (seekable); spotify URLs resolved to their YT Music video first |
| `POST /api/import` | `{url}` (track/album/playlist) or `{tracks:[...]}` (multi-select) → job_id |
| `GET /api/jobs`, `/api/jobs/{id}` | job + per-track states |
| `POST /api/jobs/{id}/resolve` | `{track_id, decision}` for `awaiting_mb` / `awaiting_conflict` tracks |
| `GET /api/mb-search?title=&artist=&album=&track_number=&year=` | manual MusicBrainz search (relaxed thresholds, no position bonus) → candidates for the no-match picker |

## Job / track state machine

Job = 1..N tracks (single, album, playlist, or search multi-select).
Per-track: `queued → downloading → tagging → importing → done | error | skipped`,
pausing at:

- **`awaiting_mb`** — no confident match (AcoustID produced no clear winner, or
  the heuristic search is below threshold): UI shows candidates; user picks a
  release, uses source metadata, or skips. Other tracks keep running. When MB
  finds **no candidates at all**, the track pauses for explicit confirmation
  before importing with source metadata; `{action: "source"|"skip", apply_all: true}`
  sets a job-wide `fallback_policy` that auto-applies to every remaining track
  that fails MB (including ones already paused — the resolve endpoint wakes them).
  The no-match panel also offers **manual MB search** (`relaxed_search`):
  looser thresholds, all strategies merged, no position bonus (MB
  occasionally returns mangled tracklists under throttling — fine for
  threshold-guarded auto-tagging, not for ordering a human picker).
- **`awaiting_conflict`** — an equivalent track already exists in the library
  (matched by normalized title+artist **or** identical albumartist+album+
  tracknumber — catches language-mismatched titles like うっせぇわ vs Usseewa).
  User chooses replace / keep / skip.

Track pause events are cleared before each wait (a consumed `asyncio.Event`
stays set and would auto-resolve the next pause with a stale decision).

## Resolving (tagging.py)

Two-stage resolution, both feeding the same candidate picker:

1. **AcoustID** (`acoustid_resolve`) — fingerprints the staged opus via
   pyacoustid + chromaprint/fpcalc, queries the AcoustID API, and returns
   candidate recordings→releases. Auto-tags a clear winner (score ≥ 90 with
   ≥ 15 margin on the 0-100 scale); otherwise the user picks. Disabled when
   `[acoustid] api_key` is empty (falls straight through to heuristics).
2. **Heuristic MB search** (`resolve_track`) — used when AcoustID finds
   nothing (common for YT re-uploads/remixes/nightcore, which aren't known
   recordings). Multi-strategy, all rate-limited to 1 req/s with 429/503 retries.

## MusicBrainz matching (tagging.py)

Multi-strategy resolve, all rate-limited to 1 req/s with 429/503 retries:

1. `artist:"X" AND recording:"Y"` — exact title match (Latin titles)
2. `artist:"X" AND release:"Z"` — album-scoped search
3. `recording:"Y"` — title only, artist filtered client-side
4. **Browse fallback** (the workhorse for language-mismatched titles):
   search artist → browse releases → find album by normalized title →
   fetch release (media+tracks) → per-track candidates scored with a +50
   bonus for exact track position (auto-tags confidently).

Scoring: title 40/25, artist 30/15, album 20, official 5, digital/cd 10.
Auto-tag if best ≥ 90 and margin ≥ 15. Candidates are enriched by fetching
the actual release — **releases without media are dropped** (MB's index
surfaces empty placeholders, e.g. a 2023 Kyougen reissue with no tracks).
When tagging, the track inside the release is located by **recording id
first** (an explicit/auto candidate pick must always win — source
positions are unreliable, e.g. Spotify search reports track 1 for tracks
that are position 9 on MB), then position, then title.
Cover art: coverartarchive; siblings with art are preferred (CAA cache).

Fetched tags mirror Picard output: musicbrainz_* MBIDs, artist_credit,
tracktotal, date/originaldate, genre (from release-group), label, catno,
barcode, asin, isrc (separate recording lookup), media, releasestatus/type,
language, comment=source URL. Cover is written to the album dir deduped:
matches any existing `*.jpg` byte-for-byte → skip; else `cover.jpg`, or the
first free `cover.N.jpg` slot (original covers are never overwritten).
**Art is never embedded in the opus** — the library keeps covers as files only.

## Conforming (conform.py)

Every track's tags are passed through `conform.conform_tags()` in `main.py`
right after tagging, BEFORE `write_tags` and BEFORE conflict detection, so the
written file, its filename, and dedup all use the same values:

- Drop anything outside the canonical KEEP-set (removes `woas`, `year`, and
  any non-standard tag a source or future tool adds). `unmatched=1` is kept —
  it marks tracks imported from source metadata because MusicBrainz had no
  match (set by `source_fallback_tags`, absent on MB-tagged imports).
- Drop empty values; `year` is folded into `date`.
- `html.unescape` on text tags (fixes `&#039;`, `&amp;`, …).
- Normalize fullwidth punctuation to ASCII (`（ ）－／` etc.).

CJK in names is kept as-is (no romanization). `conform.lint(path)` verifies
a landed file and reports violations (non-KEEP tags, embedded art, HTML
entities).

## Gotchas

- **YouTube needs an EJS JS runtime** (n-challenge solver): yt-dlp fails with
  "n challenge solving failed" unless a JS runtime (node/bun/deno) is
  available and configured via `js_runtimes`. The desktop has node/bun/deno
  (auto-detected); the thinkpad needs `js_runtimes = "bun"`.
- **Previews must be a file, not a pipe.** `/api/preview` downloads yt-dlp's
  output into `<tmp_dir>/previews` and serves it with `Content-Length` +
  `Accept-Ranges`/`Range` (Starlette 0.27's `FileResponse` has no range
  support, hence the hand-rolled 206). Piping yt-dlp straight to the response
  gives no length, so the browser can't scrub — that was the "can't seek"
  bug. Cache: 40 files / 6 h, LRU by mtime; identical requests share one
  download via a per-key lock. yt-dlp also honours YouTube's `available_at`
  (`[download] Sleeping 6.00 seconds as required by the site`), so a cold
  preview needs a few seconds before the first byte — `/api/preview-info`
  starts the download during validation to hide most of it.
- **musicbrainzngs is NOT used for parsing** — 0.7.x silently drops
  `media`/`tracks` from JSON responses. MB calls go through `requests` +
  direct JSON parsing in `tagging.py`.
- **MB WS2 lookups return objects unwrapped** — no `{"release": ...}` envelope.
- **Spotify**: official API creds from spotdl config are rate-limited
  (daily cap exhausted) — search uses SpotipyFree (no auth, internal API).
  No `preview_url` in 2024+ — Spotify previews resolve to YT Music audio.
  SpotipyFree's search is loose: queries can surface recommendations/similar
  tracks, not just exact matches (e.g. "rasputin" returns "Cheri Cheri Lady").
  Known, welcome side effect — results are truncated to `limit` client-side.
- **MB titles often differ in language** from source titles — album/position
  matching is essential, and filename collisions are avoided by content-based
  conflict detection.
- The library is user-owned: imports write atomically (temp file + rename),
  never touch m3u/playlist files, keep names WebDAV/Android-safe.
- **YouTube video search results** (`source: "youtube"`, YT Music's videos
  category) have non-authoritative channel/title metadata — covers,
  reuploads, AMVs. They're for browsing/preview; import usually falls back
  to source metadata when MusicBrainz can't match. Capped at `max(4, limit/2)`.
