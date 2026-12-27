"""Config loading (TOML) with defaults, plus logging setup."""
from __future__ import annotations

import copy
import logging
import os
import tomllib
from pathlib import Path

from . import __version__

DEFAULTS: dict = {
    "paths": {
        "library": "",   # required: where finished albums go (your Jellyfin music folder)
        "ripped": "",    # where `watch` / `rip` file ripped CDs (default: library), e.g. a local
                         # folder to `review` from into a library that may be on another machine
        "staging": "",   # default: <config dir>/work
        "logs": "",      # default: <config dir>/logs
    },
    "tools": {"cyanrip": "cyanrip", "flac": "flac", "ffmpeg": "ffmpeg", "rsgain": "rsgain"},  # ffmpeg: animated covers
    "rip": {
        "drive": "",            # "" = any drive holding an audio CD
        "drive_offset": "",     # read offset in samples, e.g. 6 (same number EAC uses)
        # {drive} and {offset} are substituted; the "-s" pair is dropped if no offset is set.
        # -N: no metadata lookup (ripflow does it). cyanrip's own ReplayGain scan is left on:
        # with -K its files came out without the disc's ISRC tags. Its ReplayGain tags are
        # dropped at tagging time and replaced by rsgain's.
        "args": ["-d", "{drive}", "-s", "{offset}", "-N", "-o", "flac", "-D", "rip"],
        "timeout_minutes": 180,
        # Where cyanrip's own output goes:
        #   file:    into cyanrip-console.txt (a plain file); ripflow follows it and repeats the
        #            progress in its log
        #   console: straight to this terminal - cyanrip rips much slower while it draws its
        #            progress in a Windows console
        #   capture: through a pipe into ripflow, saved as cyanrip-console.txt - cyanrip 0.9.3 on
        #            Windows then wrote only empty files on at least one disc
        # A rip that leaves empty files is reported as failed in every mode.
        "output": "file",
        "progress_seconds": 20,  # capture only: how often to repeat cyanrip's progress line in the log (0 = track changes only)
        "poll_seconds": 5,
        "eject": "always",      # always | success | never
        "beep": True,           # Windows only: 1 beep = fine, 3 = needs attention
    },
    "verify": {"jobs": 0},      # 0 = CPU count
    "musicbrainz": {
        "contact": "",          # your email or URL; MusicBrainz asks for one in the User-Agent
        "prefer_countries": ["US", "XW", "XE"],   # most preferred first; everything else after
        "avoid_countries": ["JP", "CN"],          # only used when nothing else fits
        "prefer_explicit": True,                  # unless the files carry a Rating=Clean tag
        "max_track_diff_seconds": 7,
        "genres": 3,
        # Add the release's disambiguation comment (shown in grey after the title on MusicBrainz;
        # the release group's when the release has none) to the album title, title-cased, in tags,
        # file names and store lookups: "Days of the New (Red Album)". A comma-separated part
        # that is one of the texts in title_comment_skip is left out - whole matches, ignoring
        # case, spacing and brackets ("[E]" = "e"). Add your own; setting this replaces the list.
        # ARTIST / ALBUMARTIST and the names use the artist's own MusicBrainz name, not the
        # name a release credits them as ("Offspring" -> "The Offspring"), like Picard's "Use
        # standardized artist names". Only for credits of one artist: "Electric Callboy feat.
        # The Offspring" stays as credited.
        "standardized_artist_names": True,
        "title_comment": True,
        "title_comment_skip": [
            "explicit", "explicit lyrics", "explicit version", "explicit edition", "explicit content",
            "explicit album", "explicit audio", "explicit release", "e", "parental advisory",
            "clean", "clean lyrics", "clean version", "clean edition", "clean content", "clean album",
            "clean audio", "clean release", "c", "edited", "edited version", "edited lyrics",
            "censored", "censored version", "uncensored", "uncensored version"],
        # also leave out comment parts that only state the audio format ("24-bit 48kHz",
        # "24bit/96kHz", "16-Bit, 44.1 kHz", "24/96", "Hi-Res Audio", "MQA")
        "title_comment_skip_formats": True,
    },
    "cover": {
        "enabled": True,
        # a local cover file at least this big (px, shorter side) is kept without asking the
        # stores; most store art is 1000-1500 px. 0 = always compare (largest wins)
        "keep_local_at": 1000,
        "sources": ["local", "itunes"],                      # largest image from these wins
        "fallback_sources": ["coverartarchive", "deezer"],   # only if none of the above has one
        "max_aspect": 1.15,     # up to this far from square is centre-cropped; beyond it, skipped
        # Apple Music's animated cover, saved as an animated cover.webp next to cover.jpg
        "animated": True,
        "animated_max_size": 1000,  # px; animated WebP files grow fast with size
        "animated_quality": 75,     # WebP quality 0-100
        "animated_fps": 0,          # 0 = keep the source frame rate
        # Largest animated cover file in MB (0 = no limit). A bigger one is encoded again, one step
        # at a time: fewer frames per second, then lower quality, then smaller, and round again. Navidrome will not read an image over
        # 20 MB (it shows its placeholder), so the default only touches covers it would refuse. An
        # existing animated cover.webp over the limit is made again (process and covers).
        "animated_max_mb": 19,
        # Covers over the limit are encoded again with several settings side by side, this many at
        # once (each uses one CPU core and ~150 MB). 0 = one fewer than the number of cores.
        "animated_jobs": 0,
        # libwebp's effort, 0-6: lower is faster but makes bigger files (2 takes about half the
        # time of 4, for files ~10% bigger). 4 is ffmpeg's default.
        "animated_compression_level": 4,
        # Name of the still cover when an animated cover.webp exists: one that Jellyfin and Navidrome do
        # not treat as album art, so they show the animation (they pick only one image per album).
        # It is also the image the embedded 600 px art is made from.
        "animated_still_name": "cover-static.jpg",
        "itunes_country": "US",
        "itunes_interval": 3.0,     # seconds between iTunes searches (Apple allows ~20 a minute)
        "apple_music_interval": 1.0,  # seconds between Apple Music lookups for animated covers
        "min_size": 600,        # the largest image found wins, but it must be at least this
        "max_size": 3000,       # larger images are scaled down to this
        "jpeg_quality": 88,
        "embed_size": 600,
        "embed_quality": 85,
    },
    "tags": {
        # Existing tags that survive a retag (everything else is replaced by MusicBrainz data).
        # A trailing * matches a prefix.
        # Typographic punctuation from MusicBrainz -> ASCII in tags and file names (curly quotes,
        # dashes, the ellipsis character...). Same as Picard's "Convert Unicode punctuation
        # characters to ASCII".
        "ascii_punctuation": True,
        "keep": ["ALBUM DYNAMIC RANGE", "DYNAMIC RANGE", "ISRC", "LYRICS", "UNSYNCEDLYRICS",
                 "MUSICBRAINZ_DISCID", "UPC"],
    },
    # Lyrics from LRCLIB (lrclib.net) next to each track: <track>.lrc (synced) or <track>.txt
    # (plain). A track that already has synced lyrics is left alone.
    "lyrics": {
        "enabled": True,
        "duration_tolerance": 15,       # seconds: results whose length differs more are ignored
        "use_album": False,             # search with the album title too (editions vary a lot)
        "remove_hidden_plain": True,    # delete a track's plain .txt once it has synced lyrics
        "recheck_days": 30,             # a track LRCLIB had nothing for is asked again after this
        "interval": 0.2,                # seconds between LRCLIB requests
    },
    "files": {
        # Other files `process` brings along from the source folder (default: all of them, and
        # folders without audio such as Scans/). Lyric files named after a track are renamed with
        # it; ones that fit no track stay behind. Files ripflow makes itself (cover.jpg,
        # cover.webp, cover-static.*, dr.txt, discid.txt, old reports) are made fresh instead;
        # ripflow.json's contents and an animated cover.webp within the size limit are kept.
        "extras": ["*"],
        # Files that are NOT brought along, though extras matches them - for files that would no
        # longer describe the album, like the album.nfo Jellyfin writes (it makes a new one).
        # Copying: they stay in the source folder. MOVING (--move, or an album processed in its
        # own folder): THEY ARE DELETED from the source folder, permanently - no recycle bin.
        # Names or wildcards, matched in the album folder itself, any case.
        "drop": ["album.nfo"],
    },
    "dr": {"enabled": True, "write_tags": True, "write_log": True},     # dynamic range (DR14)
    "rsgain": {"enabled": True, "args": ["easy", "--output", "{album}"]},
    # A web request that fails in a way that may pass (no connection, a timeout, the service busy
    # or down) is logged and retried this many times, pausing retry_wait seconds and twice as
    # long each time after (5, 10, 20, 40, 60 s; at most 60), before ripflow gives up on it.
    "network": {"retries": 5, "retry_wait": 5},
    "naming": {
        "album_dir": "{albumartist}/{album}",
        "track": "{albumartist} - {album} - {track:02d} {title}",
        "track_multidisc": "{albumartist} - {album} - {disc}-{track:02d} {title}",
        "unknown_artist": "Unknown",
        # File and folder names in plain ASCII letters: Cortége -> Cortege, Motörhead ->
        # Motorhead (Picard's "Replace non-ASCII characters"; avoids names that stop matching on
        # Mac clients over SMB). Tags keep the accents. Characters with no ASCII form
        # (Japanese, Cyrillic, runes) are kept as they are.
        "ascii_filenames": True,
        # Longest full path of a track, in characters (Windows' usual limit is 259; 0 = no limit).
        # To fit, the album name in the FILE names is cut first, then the artist name, each no
        # shorter than min_name, then the track titles, ending on a whole word where possible. Folder
        # names are not cut for this (only for the 255-byte limit on any one name).
        "max_path": 259,
        "min_name": 30,
    },
}


def _merge(base: dict, extra: dict) -> dict:
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def find_config(explicit: str | None) -> Path | None:
    candidates = [explicit, os.environ.get("RIPFLOW_CONFIG"), "ripflow.toml",
                  str(Path(__file__).resolve().parent.parent / "ripflow.toml")]
    for c in candidates:
        if c and Path(c).is_file():
            return Path(c).resolve()
    if explicit:
        raise SystemExit(f"config file not found: {explicit}")
    return None


def load(explicit: str | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    path = find_config(explicit)
    base = path.parent if path else Path.cwd()
    if path:
        with open(path, "rb") as f:
            _merge(cfg, tomllib.load(f))
    p = cfg["paths"]
    p["library"] = Path(p["library"]).expanduser() if p["library"] else None
    p["ripped"] = Path(p["ripped"]).expanduser() if p["ripped"] else p["library"]
    p["staging"] = Path(p["staging"]).expanduser() if p["staging"] else base / "work"
    p["logs"] = Path(p["logs"]).expanduser() if p["logs"] else base / "logs"
    cfg["_config_path"] = path
    contact = cfg["musicbrainz"]["contact"] or "https://github.com/ (no contact set)"
    cfg["_user_agent"] = f"ripflow/{__version__} ( {contact} )"
    from . import util
    util.RETRIES = max(0, int(cfg["network"]["retries"]))
    util.RETRY_WAIT = max(0.0, float(cfg["network"]["retry_wait"]))
    return cfg


log = logging.getLogger("ripflow")
attention_log = logging.getLogger("ripflow.attention")


def setup_logging(cfg: dict, verbose: bool = False) -> None:
    logs: Path = cfg["paths"]["logs"]
    logs.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger("ripflow")
    root.setLevel(logging.DEBUG)
    root.handlers.clear()
    console = logging.StreamHandler()
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    main = logging.FileHandler(logs / "ripflow.log", encoding="utf-8")
    main.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(main)
    att = logging.FileHandler(logs / "ATTENTION.log", encoding="utf-8")
    att.setFormatter(fmt)
    attention_log.handlers.clear()
    attention_log.addHandler(att)


def attention(msg: str) -> None:
    """Something a human should look at. Goes to ATTENTION.log (and the main log)."""
    attention_log.warning(msg)
