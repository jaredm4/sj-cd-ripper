"""Lyrics from LRCLIB (lrclib.net), saved next to each track: `<track>.lrc` for synced lyrics,
`<track>.txt` for plain ones. Jellyfin and Navidrome both read these.

Per track, not per album: a track that already has synced lyrics (a .lrc / .elrc file, or
time-stamped lyrics embedded in a LYRICS tag) is left alone; one with only plain lyrics still
gets synced ones if LRCLIB has them. The search leaves the album out (editions are named in
too many ways) and keeps only results within `duration_tolerance` seconds of the track,
preferring synced lyrics, then the closest length.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from dataclasses import dataclass

from .config import log
from .util import NetworkError, NotFound, http_get, similar

API = "https://lrclib.net/api"
SYNCED = (".lrc", ".elrc")
PLAIN = (".txt",)
_STAMP = re.compile(r"^\s*\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]", re.M)
_last_call = 0.0


@dataclass
class Found:
    synced: str = ""
    plain: str = ""
    instrumental: bool = False
    what: str = ""            # what LRCLIB matched, for the report


def is_synced(text: str) -> bool:
    return bool(text and _STAMP.search(text))


def embedded(tags: dict[str, list[str]]) -> tuple[bool, bool]:
    """(has synced, has plain) lyrics in a file's tags."""
    texts = [v for k in ("LYRICS", "SYNCEDLYRICS", "UNSYNCEDLYRICS") for v in tags.get(k, []) if v.strip()]
    return any(is_synced(t) for t in texts), any(not is_synced(t) for t in texts)


def _get(cfg: dict, path: str, **params) -> object:
    global _last_call
    wait = float(cfg["lyrics"]["interval"]) - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v})
    # lyrics are not worth a long wait: fewer retries than other services
    return json.loads(http_get(f"{API}/{path}?{query}", cfg["_user_agent"], timeout=20, retries=2))


def lookup(cfg: dict, artist: str, title: str, album: str, seconds: float) -> Found | None:
    """The best LRCLIB lyrics for a track, or None. Raises NetworkError when LRCLIB can't be
    reached (after the usual retries)."""
    c = cfg["lyrics"]
    try:
        hits = _get(cfg, "search", track_name=title, artist_name=artist,
                    album_name=album if c["use_album"] else "")
    except NotFound:
        return None
    if not isinstance(hits, list):
        return None
    tol = float(c["duration_tolerance"])
    fits = [h for h in hits
            if isinstance(h, dict) and h.get("duration") is not None
            and abs(float(h["duration"]) - seconds) <= tol
            and similar(h.get("trackName") or "", title) >= 0.6
            and similar(h.get("artistName") or "", artist) >= 0.5
            and (h.get("syncedLyrics") or h.get("plainLyrics") or h.get("instrumental"))]
    if not fits:
        return None
    best = min(fits, key=lambda h: (0 if is_synced(h.get("syncedLyrics") or "") else 1,
                                    abs(float(h["duration"]) - seconds)))
    what = (f"{best.get('artistName')} - {best.get('trackName')} ({best.get('albumName') or 'no album'}, "
            f"{float(best['duration']):.0f}s, lrclib #{best.get('id')})")
    if best.get("instrumental") and not (best.get("syncedLyrics") or best.get("plainLyrics")):
        return Found(instrumental=True, what=what)
    synced = best.get("syncedLyrics") or ""
    return Found(synced=synced if is_synced(synced) else "", plain=best.get("plainLyrics") or "", what=what)


def safe_lookup(cfg: dict, artist: str, title: str, album: str, seconds: float) -> tuple[Found | None, str]:
    """lookup() that never raises: (result, error message)."""
    try:
        return lookup(cfg, artist, title, album, seconds), ""
    except (NetworkError, OSError, ValueError) as e:
        log.warning("lyrics: LRCLIB could not be asked (%s)", e)
        return None, str(e)
