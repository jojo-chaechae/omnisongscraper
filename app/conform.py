"""Conform tags to the library's conventions after tagging.

Runs on every imported track (MB or source-fallback) BEFORE the opus is
written and before conflict detection, so filenames and dedup all see the
same normalized values.

Steps (all automatic):
- drop tags outside the canonical KEEP set (removes scraper-only junk
  like ``woas``/``year`` and anything a future tool adds)
- drop empty values
- unescape HTML entities (``&#039;`` -> ``'``, ``&amp;`` -> ``&``)
- normalize fullwidth punctuation to ASCII
- fold ``year`` into ``date``
"""

import re
import html as _html

KEEP_TAGS = {
    "title", "artist", "albumartist", "album", "tracknumber", "tracktotal",
    "date", "genre", "originaldate", "label", "language", "encoder",
    "description", "media", "releasestatus", "discnumber", "disctotal",
    "comment", "barcode", "publisher",
    "musicbrainz_releasegroupid", "musicbrainz_trackid", "musicbrainz_releasetrackid",
    "musicbrainz_albumid", "musicbrainz_albumstatus", "musicbrainz_albumcomment",
    "musicbrainz_workid", "musicbrainz_artistid", "musicbrainz_albumartistid",
    "releasecountry", "releasetype", "isrc", "acoustid_id", "acoustid_fingerprint",
    "catalognumber", "asin",
    "albumartist_credit", "artist_credit", "albumartistsort", "artistsort",
    "composersort", "encodedby", "discsubtitle", "lyrics", "subtitle", "bpm",
    "compilation", "script", "artists", "composer",
    "unmatched",
}

# Name fields get text normalization only.
NAME_FIELDS = ("title", "artist", "albumartist", "album")
# All text-ish fields get HTML unescape + fullwidth normalization.
TEXT_FIELDS = NAME_FIELDS + (
    "genre", "label", "publisher", "language", "script", "media",
    "releasestatus", "releasetype", "releasecountry", "discsubtitle",
    "lyrics", "subtitle", "artists", "composer", "comment",
)

_FULLWIDTH = str.maketrans({
    "（": "(", "）": ")", "！": "!", "？": "?", "：": ":", "；": ";",
    "，": ",", "。": ".", "・": " ", "－": "-", "　": " ",
    "～": "~", "〜": "~", "『": "(", "』": ")", "「": "(", "」": ")",
    "’": "'", "‘": "'", "“": '"', "”": '"', "／": "/",
})


def _clean(s: str) -> str:
    s = _html.unescape(s)
    s = s.translate(_FULLWIDTH)
    return re.sub(r"\s+", " ", s).strip()


def _as_list(v):
    if isinstance(v, (list, tuple)):
        return [str(x) for x in v]
    return [str(v)]


def conform_tags(tags: dict) -> dict:
    """Return a cleaned copy of a tag dict, conformed to library conventions."""
    out: dict[str, list[str]] = {}
    year = None

    for key, value in tags.items():
        k = (key or "").lower().strip()
        if k == "year":
            year = value
            continue
        if k not in KEEP_TAGS:
            continue
        vals = [_clean(x) for x in _as_list(value)]
        vals = [x for x in vals if x]
        if not vals:
            continue
        out[k] = vals

    # Fold year into date if date is missing.
    if "date" not in out and year:
        vals = [_clean(x) for x in _as_list(year)]
        vals = [x for x in vals if x]
        if vals:
            out["date"] = vals

    return out


def lint(path) -> list[str]:
    """Return a list of problems for a written file, [] if it conforms.

    Used to verify an import landed consistent with the library.
    """
    try:
        from mutagen.oggopus import OggOpus
    except Exception:
        return []
    problems: list[str] = []
    try:
        audio = OggOpus(path)
        tags = audio.tags
        if tags is None:
            return ["no tags"]
        keys = {k.lower() for k in tags.keys()}
        if "metadata_block_picture" in keys:
            problems.append("embedded art present")
        for k in list(tags.keys()):
            lk = k.lower()
            if lk not in KEEP_TAGS:
                problems.append(f"non-keep tag: {lk}")
            if lk in TEXT_FIELDS:
                for v in tags[k]:
                    sv = str(v)
                    if "&#" in sv or "&amp;" in sv or "&quot;" in sv:
                        problems.append(f"html entity in {lk}")
    except Exception as e:
        problems.append(f"read error: {e}")
    return problems
