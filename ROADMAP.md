# omnisongscraper — Roadmap

Two goals, in order:

**A. Imports should be indistinguishable from the library they join.** Right
now they aren't — measurably. Part I is the gap.

**B. Make it a tool someone else can run.** The pipeline is genuinely good;
what's personal is a thin layer of hardcoded facts about *this* library. Part
III is how to lift them out.

All numbers below are measured against the live library on the desktop:
3443 opus files, 902 album dirs, 479 artist dirs, 9.0 GB, plus 946 cover jpgs
and 611 `.lrc` files.

---

# Part I — Import fidelity (the real T0)

Exactly **12 files** in the library were written by this tool. I found them
without knowing what to look for, because they're the only files that break the
library's conventions: zero-padded tracknumber tag, no embedded art, and 6–25
tags where the library's norm is ~39.

Side-by-side, a Picard-era file vs. this tool's *best* output:

```
Doja Cat/…/09 Agora Hills.opus        Hearts2Hearts/RUDE!/01 RUDE!.opus
39 tags                                25 tags
tracknumber = 9                        tracknumber = 01      <-- diverges
tracktotal  = 15                       tracktotal  = 1
totaltracks = 15                       (absent)              <-- stripped
bpm, artists, artistsort,              (all absent)          <-- never written
albumartistsort, description,
originalyear, totaldiscs,
encoder, encodedby
metadata_block_picture                 (absent)              <-- by design?
```

### 1. `tracknumber` is zero-padded on write, and the library is bare

**3427 of 3443 files use a bare tracknumber tag** (`9`, not `09`). The 12
padded ones are this tool's imports; 4 more are blank.

`fetch_tags` (`tagging.py`) and `source_fallback_tags` both `.zfill(2)` the
tracknumber tag. The *filename* should stay padded (`09 Agora Hills.opus` — the
library is 100% consistent there) but the *tag* must not be.

One-line fix, and it's the single clearest "new import doesn't look like the
rest" tell. Pad in `library.pad_track` for the filename only.

### 2. `conform.KEEP_TAGS` strips tags that 74 % of the library has

These are standard Picard vorbis tags, present on the library, absent from
`KEEP_TAGS` — so `conform_tags` deletes them on every import:

| Tag | Library coverage |
|---|---|
| `totaltracks` | 74.2 % |
| `totaldiscs` | 74.2 % |
| `originalyear` | 73.9 % |
| `license` | 0.5 % |
| `producer` / `performer` / `engineer` / `arranger` / `mixer` / `writer` | 0.1–0.4 % |

`tracktotal` **and** `totaltracks` are both written on 2553 files — that
duplication is deliberate player-compat (different players read different
keys), and the same for `disctotal`/`totaldiscs`. This is exactly the
"shenanigans so players don't mess stuff up" layer, and conform is currently
undoing it. Same story for `description`, which duplicates `comment` (both hold
the source URL) on 85 % of files — the tool writes only `comment`.

Fix: add the missing keys to `KEEP_TAGS`, and make `fetch_tags` dual-write the
compat pairs (`tracktotal`+`totaltracks`, `disctotal`+`totaldiscs`,
`comment`+`description`).

### 3. Tags the tool never writes at all

Present in `KEEP_TAGS`, never populated by `fetch_tags`:

| Tag | Library coverage | Source |
|---|---|---|
| `artists` (multi-value) | 89 % (677 genuinely multi) | MB artist-credit list — already parsed, just not emitted |
| `artistsort` / `albumartistsort` | 89 % | MB `sort-name`, one field away in the same response |
| `acoustid_id` | 36 % | the tool *runs* AcoustID and throws the ID away |
| `bpm` | 98.5 % | not from MB — needs a local analysis pass |
| `compilation` | 22 % (401 set to `1`) | Various Artists releases; 38 of 43 files under `Various Artists/` have it |

`artists`, `artistsort`, `albumartistsort` and `acoustid_id` are all free —
the data is already in responses the tool has in hand. `compilation` is a
two-line rule (release-group type or VA albumartist MBID). `bpm` is the only
one needing real work.

### 4. Decide the embedded-art question and write it down

**2541 files (73.8 %) have embedded art** — every one of them a file with a
MusicBrainz album id, i.e. Picard's doing. AGENTS.md states "Art is never
embedded in the opus — the library keeps covers as files only", `write_tags`
enforces it, and `conform.lint` reports embedded art as a **violation**.

So the documented rule contradicts three quarters of the library, and running
the lint sweep would report 2541 problems. Either:

- the no-embed rule is the go-forward decision → say so in AGENTS.md, and make
  `lint` treat embedded art on pre-existing files as legacy, not a defect; or
- match the library → embed, and `fetch_cover` already returns the bytes.

Right now it's ambiguous, and the linter is unusable until it's settled.

### 5. Cover art: the library's convention is 640×640

946 covers, 73 distinct dimensions. Dominant: **640×640 (765 files)** —
Spotify/YTM thumbnails. Then 500×500 (81) — that's `_square_crop`'s hardcoded
output. CAA passthrough contributes the outliers: 3000×3000, and a **24.7 MB**
cover.

`fetch_cover` square-crops source thumbnails to 500×500 but passes MB/CAA art
through untouched, so which path matched decides the file size. Normalize both
to 640×640 (or whatever you settle on) and cap the bytes.

### 6. Minor conventions worth enforcing

- `releasetype` case is inconsistent (`single` ×296 vs `Single` ×4) — normalize
  in conform.
- `encoder`/`encodedby` are polluted: 1738 files hold ffmpeg's
  `Lavc62.28.102 libopus`, but 54 hold `XL Recordings`, 51 `Sony Music Labels
  Inc.`, 47 `C418` — label names leaked into an encoder field by some earlier
  tool. A one-off cleanup pass, plus a conform rule.
- No file in the library carries `unmatched=1`, including the 376 with no MBID
  — so there's currently no way to query "what did I import without a MB
  match". Worth backfilling.

---

# Part II — Lyrics are half the library and the tool doesn't know they exist

**611 `.lrc` files, in 480 of 902 album dirs (53 %), every single one correctly
paired with its opus** — same basename, synced `[mm:ss.xx]` format:

```
ヴィヴィ/Fluorite Eye's Song/01 Fluorite Eye's Song.lrc
[00:15.01] ひとの幸せのために
```

This is a first-class part of the library format and appears nowhere in the
code — not in the schema docs, not in `library.py`, not in the conflict logic.
Consequences today: an import never fetches lyrics, and **`replace` on a
conflict unlinks the opus and orphans its `.lrc`** (or leaves a stale one
pointing at the old file).

Fix, in order:
1. Teach `library.py` the sidecar exists — move/delete it with its opus, and
   count it in conflict detection.
2. Fetch synced lyrics on import from **lrclib.net** (free, no auth, exactly
   this format, and it takes track/artist/album/duration — all of which the
   tool already has). This is a small module and it doubles what an import
   produces.
3. Add `.lrc` presence to the lint sweep so you can see coverage.

For goal B this is also the single most compelling feature to have out of the
box — "downloads and tags *and* fetches synced lyrics into your library" is a
different pitch than "downloads and tags".

---

# Part III — De-personalizing it

The pipeline generalizes fine. What doesn't is a small, findable set of
hardcoded facts about *this* library:

### 7. Hardcoded personal data in function signatures

```python
def build_folder_map(library_dir, zelda_name: str = "The Legend of Zelda"):
    # The Zelda tree is excluded: its albums are organized by hand
```
`artists.py` has a default parameter naming one artist in the user's
collection. It should be `exclude_artists: list[str]` from config, defaulting
to empty.

Same class of thing: `LIBRARY_DIR` is a module-level constant resolved at
import (`config.py`), so `library.py` and `artists.py` can only ever address
one library, and tests can't point them anywhere else. Threading a `Library`
object (or at least a settable path) through is a prerequisite for both tests
and multi-library support.

### 8. `config.toml` is committed with one machine's absolute paths in it

`/home/jonas/Big_Store/Music/library`, a Chromium cookie source, and a live
AcoustID API key are all in the tracked file, while AGENTS.md documents
per-machine deltas that must be hand-edited after every rsync.

Fix: ship `config.example.toml`, gitignore `config.toml`, and support a
`config.local.toml` overlay. That's also what unbreaks the desktop/thinkpad
sync friction.

### 9. The schema itself should be a format string

`tags_to_path` hardcodes `library/(albumartist)/(album)/(NN) title.opus`. It's
a good default — but it's *the* thing anyone else will want to change first
(`{albumartist}/{year} - {album}/{disc}{track} {title}.opus`, etc.). One
template string in config, parsed once.

Related, and a genuine bug for anyone with box sets: **`discnumber` never
reaches the path**. 316 files sit on releases with `disctotal=10`, and multi-
disc albums currently flatten into one folder with repeating track numbers.
Decide `D-NN` vs `NNN` (the Zelda tree already uses 3-digit `263 Title.opus`,
873 files' worth) and apply it in both the importer and a one-off pass.

### 10. Packaging and install

- `requirements.txt` **does not produce a working install** — verified. It
  lists `spotipy` (never imported) and `musicbrainzngs` (never imported; only
  named in a docstring explaining why it *isn't* used), omits `spotipyFree`
  entirely (which `search.py` imports → `ImportError` on startup), and names
  `acoustid` where the module actually comes from **`pyacoustid`**. The
  thinkpad setup path in AGENTS.md cannot work as written.
- No `pyproject.toml`, no entry point, no version. `pip install -e .` +
  `omnisongscraper` on PATH is the baseline ask for anyone else.
- Document the non-pip deps (`yt-dlp`, `spotdl`, `ffmpeg`, `chromaprint`, a JS
  runtime) in one place with per-distro lines.
- AGENTS.md is an excellent internal doc and the wrong front door. A README
  that opens with a screenshot, the library format, and three install lines.

### 11. Tests — there are none, and Part I is why that matters

Zero tests, no CI. Every divergence in Part I is a pure-function bug that a
table test would have caught the day it appeared:

- `conform.conform_tags` — the KEEP-set, the compat pairs, fullwidth mapping,
  `year`→`date`.
- `library.tags_to_path` / `sanitize` / `pad_track` — padding in the filename
  but not the tag, the disc rule, portability.
- `artists.folder_artist` / `_pick_canonical` — `MYTH & ROID`,
  `Earth, Wind & Fire`, `IVE`/`아이브`, `TAEYANG`/`태양` are already written down
  in AGENTS.md as a test table; 1558 files (45 %) exercise the folding rule and
  936 have the multi-MBID case.
- `tagging._score_release` and `_find_track_in_release`'s recording-id-first
  priority.

None need network. Add a `tests/fixtures/` with a dozen real tag dicts pulled
from the library and this becomes a safety net for everything else on this
list.

---

# Part IV — Performance, quality, UX

### 12. Stop rescanning the whole library per track (measured: 7.5 s/track)

| Operation | Cost |
|---|---|
| `artists.build_folder_map` — opens all 3443 files | **2.16 s** |
| `library.find_existing` — opens all 3443 files again | **5.40 s** |

`import_opus` calls `invalidate_folder_map()` after *every* import, so the map
rebuilds for the next track. A 15-track album pays **≈110 s of pure disk
scanning**, growing linearly with the library.

Fix: one in-memory index (`path → tags + mtime`), built once at startup
(~3.5 s), serving both call sites, updated incrementally instead of
invalidated; persisted to `.index.json` keyed on (path, mtime, size). Both
callers already live in `library.py`, so it's contained — and it's what makes
items 13 and 17 nearly free.

### 13. Cache MusicBrainz responses

Every MB call is globally serialized at 1 req/s and nothing is cached. Per
track, an album import re-resolves the same artist MBID and re-downloads the
same release JSON: `_enrich_candidate` fetches a full release per candidate
(up to 6), `_album_browse_candidates` does artist-search → browse → release
fetch *again per track*, and `fetch_tags` refetches the chosen release plus the
release-group plus the recording.

A memo on `(path, params)` collapses an album import to roughly one track's
worth of MB traffic — and makes `MAX_CONCURRENT=4` mean something for MB-bound
work, which today it doesn't.

### 14. Jobs: no eviction, no cancel, no retry, and a starvation bug

`jobs` is never pruned or persisted. The three `await track.event.wait()` calls
have **no timeout**, so four tracks left in `awaiting_mb` overnight permanently
exhaust `MAX_CONCURRENT` and every later job hangs at `queued` with nothing in
the UI explaining why.

Fix in order: auto-evict finished jobs; `POST /cancel`; per-track `retry`
(a failed track is currently dead — you re-search from scratch). Also
`_jobs_lock` is declared and never used — use it or delete it.

### 15. Duration sanity check

Nothing compares downloaded audio length to expected length. A 60-minute album
upload, a 10-second clip, or a nightcore edit imports silently under confident
MB tags. Both numbers are already in hand (`TrackResult.duration`, MB track
`length`). Beyond ~15 % drift, pause instead of importing. Cheapest catch on
this list for the failure mode that's hardest to notice later.

### 16. AcoustID compares two score scales with one threshold

`acoustid_resolve` returns fingerprint confidence ×100 and is judged by the
same `AUTO_SCORE=90 / AUTO_MARGIN=15` used for the heuristic *metadata* score.
Different things: a 0.97 fingerprint says "this is that recording" and nothing
about *which release*, yet the code takes `recs[0]` and the first 5 releases in
API order — so a correct fingerprint routinely picks a random compilation over
the album you searched for. Worse, the margin test is near-meaningless there:
several releases of one recording share a score, margin 0, so a *perfect*
match falls through to the manual picker.

Fix: separate thresholds, and rank the identified recording's releases with the
existing `_score_release` against the source album/year.

### 17. Show "already in library" in search results

You can't tell you own a song until you've paid for a download, a fingerprint
and an MB resolve and hit the conflict dialog. With the index from item 12 it's
a dict lookup at search time. Highest UX-value-per-line item here, and it's the
obvious demo feature for goal B.

### 18. Replace the 2.5 s full re-render poll

`app.js` re-fetches and `innerHTML`-rebuilds the entire open job every 2.5 s.
That's why candidate selection and manual-search state have to be mirrored in
module globals to survive. An SSE endpoint pushing deltas removes both the
workaround and the load.

### 19. Smaller items

- Edit-metadata-before-import on the `awaiting_mb` panel — for `source:
  "youtube"` results the metadata is usually *almost* right, and today the only
  options are "import it wrong" or "skip".
- `conform.lint` is written and never called. Wire it into post-import, and add
  `python -m app.lint` for library sweeps (see item 4 first).
- `print()` is the entire logging strategy — ~15 calls carrying 429 backoffs,
  MB throttling and AcoustID failures, going nowhere but the terminal that ran
  `run.sh`. On the thinkpad over Tailscale that's no diagnostics at all.
- A CLI (`python -m app.cli import <url>`) for batch/SSH use and as a non-
  FastAPI test entry point.
- 29 album dirs are missing `cover.jpg`; 41 have `cover.N.jpg` siblings. Worth
  a lint rule and a backfill.
- `asyncio.get_event_loop()` in `_create_job` → `asyncio.create_task`.
- `search_all` returns up to `limit * 2` while the endpoint advertises `limit`.
- `/api/preview` spawns unbounded `yt-dlp` processes, and `/api/preview-info`
  runs a full `--simulate` (up to 45 s) immediately before the stream resolves
  the same URL again — no shared cache.
- Binding `0.0.0.0` with no auth is fine on a tailnet, but the import endpoint
  writes to the filesystem. Note it in the docs before anyone else runs this.

---

# Suggested order

1. **Part I, items 1–3** — padding, `KEEP_TAGS`, the free MB fields. A day's
   work, and it stops the library from accumulating files that don't match it.
   Do this before importing anything else.
2. **Item 4** — settle embedded art, because item 19's lint sweep is blocked on
   it and it's a one-way decision for the collection.
3. **Item 12 + 13** (index + MB cache) — the ~110 s/album of scanning and the
   serialized refetching are what make album imports slow.
4. **Item 17** — falls out of the index; changes daily use the most.
5. **Part II** (lyrics) — half the library already has them; the tool should
   too, and it's the best feature to lead with.
6. **Item 11** (tests) before attempting items 9 or 16.
7. **Part III** in whatever order suits, once the above stops moving.
