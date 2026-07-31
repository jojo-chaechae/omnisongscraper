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

## Running

```bash
cd ~/Big_Store/Projects/omnisongscraper
./run.sh            # or: python3 -m app.main
```

Config in `config.toml` (port, library dir, spotdl creds path, concurrency).

## Architecture

```
static/            vanilla JS SPA (index.html, app.js, style.css)
app/
├── main.py        FastAPI + asyncio job queue + per-track state machine
├── search.py      YT Music + Spotify adapters → TrackResult; URL→tracklist
├── preview.py     yt-dlp audio streaming proxy (exact track audio)
├── download.py    yt-dlp/spotdl → opus staging; 429 global backoff, 403 retries
├── tagging.py     MusicBrainz resolve/score, tag writer, cover art
├── library.py     schema-safe naming, atomic moves, content-based dup detection
└── config.py      config.toml + spotdl credential access
```

## API

| Endpoint | Purpose |
|---|---|
| `GET /api/search?q=` | merged results from both sources (deduped, spotify preferred) |
| `GET /api/preview?url=&title=&artist=` | streams exact audio via yt-dlp; spotify URLs resolved to their YT Music video first |
| `POST /api/import` | `{url}` (track/album/playlist) or `{tracks:[...]}` (multi-select) → job_id |
| `GET /api/jobs`, `/api/jobs/{id}` | job + per-track states |
| `POST /api/jobs/{id}/resolve` | `{track_id, decision}` for `awaiting_mb` / `awaiting_conflict` tracks |

## Job / track state machine

Job = 1..N tracks (single, album, playlist, or search multi-select).
Per-track: `queued → downloading → tagging → importing → done | error | skipped`,
pausing at:

- **`awaiting_mb`** — MusicBrainz match below the auto threshold (or no match):
  UI shows candidates; user picks a release, uses source metadata, or skips.
  Other tracks keep running.
- **`awaiting_conflict`** — an equivalent track already exists in the library
  (matched by normalized title+artist **or** identical albumartist+album+
  tracknumber — catches language-mismatched titles like うっせぇわ vs Usseewa).
  User chooses replace / keep / skip.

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
Cover art: coverartarchive; siblings with art are preferred (CAA cache).

Fetched tags mirror Picard output: musicbrainz_* MBIDs, artist_credit,
tracktotal, date/originaldate, genre (from release-group), label, catno,
barcode, asin, isrc (separate recording lookup), media, releasestatus/type,
language, comment=source URL, woas for spotify. Cover embedded via
`METADATA_BLOCK_PICTURE` (base64) **and** written to the album dir deduped:
matches any existing `*.jpg` byte-for-byte → skip; else `cover.jpg`, or the
first free `cover.N.jpg` slot (original covers are never overwritten).

## Gotchas

- **musicbrainzngs is NOT used for parsing** — 0.7.x silently drops
  `media`/`tracks` from JSON responses. MB calls go through `requests` +
  direct JSON parsing in `tagging.py`.
- **MB WS2 lookups return objects unwrapped** — no `{"release": ...}` envelope.
- **Spotify**: official API creds from spotdl config are rate-limited
  (daily cap exhausted) — search uses SpotipyFree (no auth, internal API).
  No `preview_url` in 2024+ — Spotify previews resolve to YT Music audio.
- **MB titles often differ in language** from source titles — album/position
  matching is essential, and filename collisions are avoided by content-based
  conflict detection.
- The library is user-owned: imports write atomically (temp file + rename),
  never touch m3u/playlist files, keep names WebDAV/Android-safe.
