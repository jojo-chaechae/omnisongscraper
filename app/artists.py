"""Artist-folder naming: collab folding + library-derived canonical names.

The library folder for an albumartist credit is:
- a genuine multi-artist credit (2+ albumartist MBIDs, e.g. ``Arcane & League of
  Legends``, ``S3RL feat. Mixie Moon``) folds to the first/main artist;
- a sole artist (1 MBID) uses the artist's own name (band names like
  ``MYTH & ROID``, ``Earth, Wind & Fire`` are preserved);
- when the library already holds a folder for that artist's MBID, the most
  common folder spelling wins (``IVE`` vs ``아이브``, ``TAEYANG`` vs ``태양``),
  so new imports land in the existing folder.

Tags keep the raw Picard/MB credit — only the derived folder name folds.
"""

import re
from collections import Counter, defaultdict

from mutagen.oggopus import OggOpus

COLLAB = re.compile(
    r'\s*(?:&|,|\bfeat(?:uring)?\b\.?|\bft\.?|\bwith\b|\bvs\.?|\band\b| \+ |\(vo\.?)',
    re.IGNORECASE)
CJK = re.compile(r'[\u3040-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uAC00-\uD7AF]')


def folder_artist(albumartist: str, mbids: list[str]) -> str:
    """Base artist-folder name for a credit (collab folding only)."""
    if len(mbids) > 1:
        return COLLAB.split(albumartist.strip())[0]
    return albumartist.strip()


def artist_folder(albumartist: str, mbids: list[str], folder_map: dict) -> str:
    """Canonical library folder for a credit (folding + library majority)."""
    primary = mbids[0] if mbids else None
    if primary and primary in folder_map:
        return folder_map[primary]
    return folder_artist(albumartist, mbids)


def _pick_canonical(names: Counter) -> str:
    """Deterministic canonical name from a Counter of candidate names.

    Tie-break order: majority count, then native-script spelling, then longest.
    Mirrors the one-off library merge pass so the pipeline and the reorganized
    library stay consistent.
    """
    mx = max(names.values())
    cands = [n for n, c in names.items() if c == mx]
    if len(cands) == 1:
        return cands[0]
    native = [n for n in cands if CJK.search(n)]
    if len(native) == 1:
        return native[0]
    if len(native) > 1:
        cands = native
    return max(cands, key=len)


def build_folder_map(library_dir, zelda_name: str = "The Legend of Zelda") -> dict:
    """MBID -> canonical artist-folder name, from the current library.

    The Zelda tree is excluded: its albums are organized by hand and don't
    follow the artist-folder schema.
    """
    counts = defaultdict(Counter)
    for f in library_dir.rglob("*.opus"):
        if zelda_name in f.parts:
            continue
        try:
            audio = OggOpus(f)
            ids = audio.get("musicbrainz_albumartistid")
            if not ids:
                continue
            counts[str(ids[0])][f.parent.parent.name] += 1
        except Exception:
            continue
    return {m: _pick_canonical(c) for m, c in counts.items()}
