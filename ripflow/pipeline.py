"""The shared pipeline: verify -> identify -> cover art -> tag -> file into the library.

Used directly by `ripflow process <folder>` and by the disc watcher after each rip.
"""
from __future__ import annotations

import filecmp
import fnmatch
import io
import os
import time
import re
import shutil
import subprocess
import dataclasses
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import albumstate, changes, disclog, lyrics
from .config import attention, log
from .animated import Unavailable as AnimatedUnavailable, animated_cover
from .cover import (apple_album_id, find_cover, is_animated, local_still_files, migrate_legacy_names, oversized_animation,
                    park_static_webp, settle_still, write_replacing)
from .dr import measure_album, measure_track, write_log as write_dr_log
from .discid import Toc, toc_from_param, toc_from_samples
from .flacfile import FlacError, FlacInfo, read_info, read_picture, write_tags
from .musicbrainz import Album, MusicBrainz, build_album, identify, other_discs, release_fits, track_numbers
from .ripper import RipResult
from .util import AUDIO, NetworkError, NotFound, ascii_name, ascii_punctuation, similar, lead_int, natural_key, safe_component, safe_field, fit_stems
from .verify import check_many, pick_decoder



@dataclass
class Outcome:
    source: Path
    dest: Path | None = None
    label: str = ""
    problems: list[str] = field(default_factory=list)
    report: list[str] = field(default_factory=list)
    album_report: Path | None = None     # copy of the report kept in the album folder
    decision: str = ""                   # with --ask: "applied" (y), "skipped" (s) or "unchanged"
    release: str = ""                    # MusicBrainz release id used, if any

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class Item:
    src: Path
    info: FlacInfo
    track: int
    title: str
    tags: dict[str, list[str]] | None    # None = leave the file's tags alone
    disc: int = 1


def _carry_tags(items, wanted) -> None:
    """Tags the retag would drop (ReplayGain; DR when not in [tags] keep) stay on the tracks."""
    for it in items:
        if it.tags is not None:
            it.tags = {**it.tags, **{k: v for k, v in it.info.tags.items() if wanted(k)}}


def _kept(cfg: dict, info: FlacInfo) -> dict[str, list[str]]:
    """Existing tags allowed to survive a retag ([tags] keep; a trailing * matches a prefix)."""
    keep = [k.upper() for k in cfg["tags"]["keep"]]
    exact, prefixes = {k for k in keep if not k.endswith("*")}, tuple(k[:-1] for k in keep if k.endswith("*"))
    return {k: v for k, v in info.tags.items() if k in exact or (prefixes and k.startswith(prefixes))}


def disc_isrcs(own: list[str], musicbrainz: list[str], repeated: set[str]) -> tuple[list[str], str]:
    """A track's ISRCs and a note when one was replaced. The disc's own (or the file's) come
    first and alone; MusicBrainz's are used when the track has none. An ISRC that the disc gives
    to more than one track is likely a misread (drives can return the previous track's code), so
    it stays only where MusicBrainz agrees or knows none; otherwise MusicBrainz's replace it."""
    own = list(dict.fromkeys(v.upper().replace("-", "") for v in own if v.strip()))
    keep = [x for x in own if x not in repeated or x in musicbrainz or not musicbrainz]
    if own and not keep:
        return list(musicbrainz), (f"ISRC {', '.join(own)} is on another track of this disc too; "
                                   f"MusicBrainz has {', '.join(musicbrainz)} - using that")
    return keep or list(musicbrainz), ""


def _album_tags(cfg: dict, album: Album, n: int, info: FlacInfo, discid: str | None,
                repeated: set[str] = frozenset(), notes: list | None = None) -> dict[str, list[str]]:
    t = album.tracks[n - 1]
    one = lambda v: [str(v)] if v not in ("", None) else []
    tags = {
        "TITLE": one(t.title), "ARTIST": one(t.artist), "ARTISTS": t.artists, "ARTISTSORT": one(t.artist_sort),
        "ALBUM": one(album.title), "ALBUMARTIST": one(album.artist), "ALBUMARTISTS": album.artists,
        "ALBUMARTISTSORT": one(album.artist_sort),
        "TRACKNUMBER": one(n), "TRACKTOTAL": one(len(album.tracks)), "TOTALTRACKS": one(len(album.tracks)),
        "DISCNUMBER": one(album.disc), "DISCTOTAL": one(album.disc_total), "TOTALDISCS": one(album.disc_total),
        "DATE": one(album.date), "ORIGINALDATE": one(album.original_date),
        "ORIGINALYEAR": one(album.original_date[:4]), "GENRE": album.genres,
        "LABEL": album.labels, "CATALOGNUMBER": album.catalogs, "BARCODE": one(album.barcode),
        "ASIN": one(album.asin), "SCRIPT": one(album.script),
        "MEDIA": one(album.media), "RELEASECOUNTRY": one(album.tag_country),
        "RELEASESTATUS": one(album.status), "RELEASETYPE": one(album.release_type),
        "COMPILATION": one(1) if album.various else [],
        "MUSICBRAINZ_ALBUMID": one(album.mbid), "MUSICBRAINZ_RELEASEGROUPID": one(album.group_id),
        "MUSICBRAINZ_ALBUMARTISTID": album.artist_ids, "MUSICBRAINZ_ARTISTID": t.artist_ids,
        "MUSICBRAINZ_TRACKID": one(t.recording_id), "MUSICBRAINZ_RELEASETRACKID": one(t.track_id),
    }
    kept = _kept(cfg, info)
    # ISRCs: the disc's / file's own; MusicBrainz's where there are none or one looks misread
    isrcs, note = disc_isrcs(kept.pop("ISRC", []), t.isrcs, repeated)
    if note and notes is not None:
        notes.append(f"track {n}: {note}")
    tags.update(kept)
    tags["ISRC"] = isrcs
    if discid:
        tags["MUSICBRAINZ_DISCID"] = [discid]
    return {k: v for k, v in tags.items() if v}


def _read_discid_txt(folder: Path) -> tuple[str | None, Toc | None]:
    f = folder / "discid.txt"
    if not f.is_file():
        return None, None
    kv = dict(l.split("=", 1) for l in f.read_text(encoding="utf-8", errors="replace").splitlines()
              if "=" in l and not l.startswith(("#", "http")))
    return kv.get("discid", "").strip() or None, toc_from_param(kv.get("toc", ""))


# Files ripflow makes itself. Brought along they would describe the old files, so they never
# are (rip logs of a ripped album are moved separately, see below).
REPORT = "ripflow-report.log"
GENERATED = ["discid.txt", albumstate.FILE, "dr.txt", "dr-disc*.txt", "rip.log", "rip-disc*.log", "*.ripflow-tmp",
             "ripflow-report*.log"]
GENERATED_COVERS = ["cover.jpg", "cover.webp", "cover orig.jpg", "cover orig.webp"]


PER_TRACK = {".lrc", ".elrc", ".txt"}   # files that belong to one track and must keep its name
_NUMBERED = re.compile(r"(?:^|\s-\s)(?:(\d{1,2})-)?(\d{1,3})(?:\.|\s|-|_)+\s*(.*)$")


def match_track(stem: str, tracks: list[dict], disc: int = 1) -> dict | None:
    """The track a per-track file (lyrics) belongs to. tracks: dicts with src (source stem),
    new (new stem), track (number) and titles (source and new title).
    1. same name as the track's source file
    2. the track number in the name ("01. Title", "1-01 Title", "Artist - Album - 01 Title"),
       but only if the title in the name also resembles that track's title
    3. a near-identical title, when the name has no number"""
    for t in tracks:
        if t["src"].lower() == stem.lower():
            return t
    scored = [(fit, t) for t in tracks if (fit := match_fit(stem, t, tracks, disc)) is not None]
    return max(scored, key=lambda x: x[0])[1] if scored else None


def match_fit(stem: str, t: dict, tracks: list[dict], disc: int = 1) -> float | None:
    """How well a per-track file name fits track t (higher is better), or None if it doesn't:
    rule 2 or 3 of match_track. The fit is how closely the title in the name resembles the
    track's, so of two lyric files for one track ("01. Title" and "01. Title - old copy") the
    one whose title is closer wins."""
    title = lambda text: max((similar(text, x) for x in t["titles"] if x), default=0)
    m = _NUMBERED.search(stem)
    if m:
        d, n, text = int(m.group(1) or disc), int(m.group(2)), m.group(3).strip()
        if d != t.get("disc", disc) or t["track"] != n \
                or sum(x["track"] == n and x.get("disc", disc) == d for x in tracks) != 1:
            return None
        if not text:
            return 0.6
        fit = title(text)
        return fit if fit >= 0.6 else None
    fit = title(stem)
    return fit if fit >= 0.9 else None


def dropped_files(cfg: dict, folder: Path) -> list[Path]:
    """Files in the album folder that [files] drop names: never brought along; deleted when moving."""
    pats = [p.lower() for p in cfg["files"].get("drop") or []]
    if not pats or not folder.is_dir():
        return []
    return sorted(f for f in folder.iterdir()
                  if f.is_file() and any(fnmatch.fnmatchcase(f.name.lower(), p) for p in pats))


def plan_extras(cfg: dict, src_dir: Path, dest_dir: Path, tracks: list[dict], disc: int = 1,
                covers_managed: bool = True) -> list[tuple[Path, Path]]:
    """(source, destination) for the extra files to bring along. A file named exactly like a
    source track follows that track's new name; a lyric file is matched to its track even if
    the names differ (see match_track). Cover files are left behind only when ripflow makes
    the covers this run (not with --no-cover)."""
    patterns = [p.lower() for p in cfg["files"]["extras"]]
    still = cfg["cover"]["animated_still_name"]
    # (cover.webp is looked at below: a still one is parked, an animated one handled elsewhere)
    skip = [g.lower() for g in GENERATED + ([c for c in GENERATED_COVERS if c != "cover.webp"] + [still]
                                            if covers_managed else [])] \
        + [p.lower() for p in cfg["files"].get("drop") or []]
    # .txt files come along only as a track's plain lyrics (named after it): see below
    files = [f for f in sorted(src_dir.iterdir(), key=lambda p: natural_key(p.name))
             if f.is_file() and f.suffix.lower() not in AUDIO
             and not any(fnmatch.fnmatchcase(f.name.lower(), g) for g in skip)
             and (any(fnmatch.fnmatchcase(f.name.lower(), p) for p in patterns) or f.suffix.lower() == ".txt")]
    exact = lambda f: next((t for t in tracks if t["src"].lower() == f.stem.lower()), None)
    chosen = {f: exact(f) for f in files}
    # Per file, not per album: a lyric file still named like its track keeps that match, and
    # only the others (e.g. left with an old name when the tracks were converted and renamed)
    # are matched by number and title - among the tracks no lyric file matched exactly.
    # The closest fits are settled first, so a stray copy can't take a track from its own
    # lyric file just because its name sorts first.
    claimed = {id(t) for f, t in chosen.items() if t and f.suffix.lower() in PER_TRACK}
    pairs = sorted(((fit, i, f, t) for i, f in enumerate(files)
                    if chosen[f] is None and f.suffix.lower() in PER_TRACK
                    for t in tracks if id(t) not in claimed
                    and (fit := match_fit(f.stem, t, tracks, disc)) is not None),
                   key=lambda x: (-x[0], x[1]))
    for fit, i, f, t in pairs:
        if chosen[f] is None and id(t) not in claimed:
            chosen[f] = t
            claimed.add(id(t))
    plan = []
    for f in files:
        t = chosen[f]
        if t is None and f.suffix.lower() in (".lrc", ".elrc"):
            continue                          # lyrics that fit no track: left in the source folder
        if t is None and f.suffix.lower() == ".txt" and not any(fnmatch.fnmatchcase(f.name.lower(), p) for p in patterns):
            continue                          # a text file that is not a track's lyrics
        target = dest_dir / ((t["new"] + f.suffix) if t else f.name)
        if covers_managed and f.name.lower() == "cover.webp":
            if is_animated(f):
                continue                      # handled with the animated cover (kept or made anew)
            target = dest_dir / (Path(still).stem + ".webp")     # a still cover.webp is parked
        if not _same(f, target):
            plan.append((f, target))
    return plan


def _same(a: Path, b: Path) -> bool:
    try:
        return a.exists() and b.exists() and os.path.samefile(a, b)
    except OSError:
        return False


def process_folder(cfg: dict, folder: Path, *, move: bool = False, dry_run: bool = False,
                   forced_release: str | None = None, rip: RipResult | None = None,
                   no_cover: bool = False, ignore_local_art: bool = False, only_local_art: bool = False,
                   chooser=None, confirm: bool = False, show_art: bool = False,
                   prefer_discid: bool = False, always_ask: bool = False, measured: str = "default") -> list[Outcome]:
    """Process every album found under `folder`. One album = one directory (+ disc number).

    confirm (process --ask, review): before changing anything, show a before/after table and
    ask y (go ahead), n (wrong release: pick another) or s (skip the album; Outcome.decision
    says which). show_art: also open a before/after picture of the cover art.

    measured (dynamic range / ReplayGain): "default" measures them on every run; "keep" leaves
    them alone on an existing album whose tracks all have the tags; "force" measures them again
    even then (review --rescan)."""
    folder = Path(folder)
    if cfg["paths"]["library"] is None:
        raise SystemExit("set [paths] library in ripflow.toml first")
    files = sorted((p for p in folder.rglob("*") if p.suffix.lower() == ".flac" and p.is_file()),
                   key=lambda p: (str(p.parent), natural_key(p.name)))
    infos: dict[Path, FlacInfo | None] = {}
    for p in files:
        try:
            infos[p] = read_info(p)
        except (FlacError, OSError):
            infos[p] = None
    groups: dict[tuple, list[Path]] = {}
    for p in files:
        broken = rip is not None or any(infos[q] is None for q in files if q.parent == p.parent)
        # all discs in a folder are one album, done in one pass (one release, filed together)
        groups.setdefault((p.parent if rip is None else folder, 0), []).append(p)
    if not groups:
        log.warning("no FLAC files under %s", folder)
    # An album folder with other audio files besides FLAC (say some tracks are .opus) is left
    # alone: ripflow would see too few tracks to match it, and would split the album.
    outcomes: list[Outcome] = []
    if rip is None:
        for key in list(groups):
            others = sorted((p.name for p in key[0].iterdir()
                             if p.is_file() and p.suffix.lower() in AUDIO - {".flac"}), key=natural_key)
            if others:
                del groups[key]
                if any(o.source == key[0] for o in outcomes):
                    continue                 # one note per folder (multi-disc groups)
                out = Outcome(source=key[0], label=key[0].name)
                kinds = ", ".join(sorted({Path(n).suffix.lower() for n in others}))
                out.problems.append(f"has {len(others)} non-FLAC audio file(s) ({kinds}) - left untouched; "
                                    "replace them with FLAC to process this album")
                out.report += [f"Folder: {key[0]}", "Non-FLAC audio files:"] + [f"  {n}" for n in others]
                outcomes.append(_finish(cfg, out, dry_run))
    mb = MusicBrainz(cfg)
    return outcomes + [_process_album(cfg, mb, g, infos, move=move, dry_run=dry_run, forced_release=forced_release,
                           rip=rip, no_cover=no_cover, ignore_local_art=ignore_local_art,
                           only_local_art=only_local_art, chooser=chooser, confirm=confirm, always_ask=always_ask,
                           show_art=show_art, prefer_discid=prefer_discid, measured=measured)
            for key, g in groups.items()]


TITLE_COMMENT = "title_comment"     # ripflow.json: {"text": "(1995 Remaster)" or "", "release": mbid}
COVER_CHOICE = "cover_choice"       # ripflow.json: {"source": "local", "chosen": date} - you pressed l


def _suffix_of(album) -> str:
    """The comment part of the album's title as it stands ("(1995 Remaster)"), or ""."""
    return album.title[len(album.bare_title):].strip() if album.title.startswith(album.bare_title) else ""


def _folder_comment(folder: str, title: str) -> str:
    """Bracketed text in the folder's name that the title doesn't have - "(1995 remaster)" in
    "Kill 'Em All (1995 remaster)" - offered as a hint when you're asked for a comment."""
    have = title.lower()
    return " ".join(m for m in re.findall(r"\([^()]*\)|\[[^\[\]]*\]", folder) if m.lower() not in have)


def _process_album(cfg, mb, files, infos, *, move, dry_run, forced_release, rip, no_cover,
                   ignore_local_art=False, only_local_art=False, chooser=None, confirm=False,
                   show_art=False, repick=False, checks=None, turned_down="", prefer_discid=False,
                   ndiscs=None, title_comment=None, always_ask=False, pin_local=False, measured="default") -> Outcome:
    src_dir = files[0].parent
    out = Outcome(source=src_dir)
    say = out.report.append
    stamp = datetime.now().strftime("%Y-%m-%d %H.%M.%S")
    say(f"ripflow report  {stamp}")
    say(f"source: {src_dir}  ({len(files)} files, {'ripped from CD' if rip else 'existing files'})")

    # 1. integrity -------------------------------------------------------------
    checks = checks or check_many(files, pick_decoder(cfg), cfg["verify"]["jobs"])
    say("\n== File integrity (full decode vs header, audio MD5) ==")
    for c in checks:
        say(f"  {c.status:18} md5={c.md5:8} {c.path.name}" + (f"  [{c.errors}]" if c.errors else "")
            + (f"  missing {c.missing_seconds:.3f}s" if c.status == "TRUNCATED" else ""))
        if not c.ok:
            out.problems.append(f"integrity {c.status}: {c.path.name}")
    # a rip that needs a look is noted in ripflow.json for `review` to warn about. Right away in
    # the staging folder, so the note survives if the album is not filed; again with the album below
    issues = None
    if rip:
        bad_files = {lead_int(infos[c.path].tag("TRACKNUMBER") if infos.get(c.path) else c.path.name,
                              lead_int(c.path.name)): c.status for c in checks if not c.ok}
        issues = disclog.rip_issues(rip.status, rip.tracks, bad_files, rip.message, albumstate.today())
        if issues and not dry_run:
            try:
                albumstate.update(src_dir, **{disclog.KEY: {"1": {disclog.ISSUES: issues}}})
            except OSError as e:
                log.warning("could not note the rip issues in %s: %s", src_dir, e)
    if any(infos[p] is None for p in files):
        out.problems.append("unreadable FLAC file(s) - album left untouched")
        return _finish(cfg, out, dry_run)

    # 2. rip verification ------------------------------------------------------
    if rip:
        say(f"\n== AccurateRip (from the cyanrip log): {rip.status} ==")
        for t in rip.tracks:
            say(f"  track {t.number:2}: {t.state:10} conf={t.confidence:<4} {t.detail}")
        if rip.message:
            say(f"  note: {rip.message}")
        why = {"UNVERIFIED": "disc is not in AccurateRip, so the rip could not be cross-checked",
               "SUSPECT": "AccurateRip MISMATCH on track(s) "
                          + ", ".join(str(t.number) for t in rip.tracks if t.state == "mismatch"),
               "FAILED": "rip reported failures: " + rip.message,
               "UNKNOWN": "could not read AccurateRip results from the rip log " + rip.message}
        if rip.status in why:
            out.problems.append(why[rip.status])

    # 3. order, disc id, identification ---------------------------------------
    disc_of = {p: 1 if rip else lead_int(infos[p].tag("DISCNUMBER"), 1) for p in files}
    discs_here = sorted(set(disc_of.values()))
    keys = [(disc_of[p], lead_int(infos[p].tag("TRACKNUMBER"))) for p in files]
    if all(k[1] for k in keys) and len(set(keys)) == len(keys):
        files = [p for _, p in sorted(zip(keys, files), key=lambda x: x[0])]
    else:
        files = sorted(files, key=lambda p: disc_of[p])          # stable: name order within a disc
    if not rip:
        ndiscs = len(discs_here)          # how many discs this folder holds (ranks releases)
    # identification works from the folder's first disc; the others are matched to the same
    # release afterwards, disc number by disc number
    all_files = files
    files = [p for p in all_files if disc_of[p] == discs_here[0]]
    flacs = [infos[p] for p in files]
    if rip and len(rip.tracks) == len(flacs):       # ISRCs from the rip log, if the files lack them
        for info, t in zip(flacs, rip.tracks):
            if t.isrc and not info.tag("ISRC"):
                info.tags["ISRC"] = [t.isrc]

    txt_id, txt_toc = _read_discid_txt(src_dir)
    tag_ids = {i.tag("MUSICBRAINZ_DISCID", "DISCID") for i in flacs}
    # the disc as ripflow.json recorded it (at rip time, or `ripflow discids` from a rip log)
    known = None if rip else disclog.stored(albumstate.load(src_dir), lead_int(flacs[0].tag("DISCNUMBER"), 1))
    learned_disc = None
    if not rip and not known:
        # no record yet: a rip log of this disc in the folder (cyanrip's) serves as well
        samples = [i.total_samples for i in flacs]
        log_disc = next((d for d in disclog.logs_in(src_dir)
                         if d.source.lower().startswith("rip") and disclog.fits(d.toc, samples)), None)
        if log_disc:
            known = log_disc.entry(albumstate.today())
            learned_disc = (lead_int(flacs[0].tag("DISCNUMBER"), 1), known)
    known_toc = toc_from_param(known.get("toc", "")) if known else None
    if known and (not known_toc or known_toc.discid != known["discid"]
                  or not disclog.fits(known_toc, [i.total_samples for i in flacs])):
        say(f"  ripflow.json's disc {known['discid']} does not match these files - not used")
        known = known_toc = None
    discid = (rip.discid if rip else None) or (known and known["discid"]) or txt_id \
        or (tag_ids.pop() if len(tag_ids) == 1 else "") or None
    cd_like = all(i.sample_rate == 44100 and i.bps == 16 and i.channels == 2 for i in flacs)
    toc = known_toc or txt_toc or (toc_from_samples([i.total_samples for i in flacs]) if cd_like else None)
    how = f" (from ripflow.json, recorded from {known.get('from', '?')})" if known else ""
    say(f"\n== Identification ==\n  disc id: "
        f"{(discid + how) if discid else (toc.discid + ' (computed from track lengths)' if toc else 'n/a')}")
    if toc:
        say(f"  toc: {toc.toc_param}")

    # A folder that still carries our discid.txt / rip log is one of our own CD rips.
    from_cd = bool(rip or known or txt_id or any(src_dir.glob("rip*.log")))
    say(f"  treated as: {'CD rip (prefer CD releases)' if from_cd else 'existing files (prefer Digital Media)'}")
    if turned_down:
        say(f"  you turned down release {turned_down}; "
            + (f"using the one you entered, {forced_release}" if forced_release else "picking again"))
    if known and known.get("mcn"):
        # the barcode the disc itself carries decides between releases (not written as a tag)
        id_infos = [dataclasses.replace(i, tags={**i.tags, "DISC_MCN": [known["mcn"]]}) for i in flacs]
    else:
        id_infos = flacs
    ident = identify(mb, cfg, id_infos, discid=discid, toc=toc, forced_release=None if repick else forced_release,
                     source="rip" if from_cd else "files", chooser=chooser, repick=repick,
                     prefer_discid=prefer_discid, ndiscs=ndiscs,
                     disc_pos=None if rip else discs_here[0])
    files = all_files
    flacs = [infos[p] for p in files]
    say(f"  method: {ident.method}")
    for line in ident.candidates + [f"  note: {n}" for n in ident.notes]:
        say("  " + line)
    if ident.skipped:
        out.label = src_dir.name
        out.decision = "skipped"
        say("\n(skipped at your request - nothing was changed)")
        return _finish(cfg, out, dry_run)

    if confirm and not dry_run and ident.offline:
        out.label = src_dir.name
        out.problems.append("MusicBrainz unreachable - album left untouched, re-run later")
        return _finish(cfg, out, dry_run)

    naming = cfg["naming"]
    album = ident.album
    # the title's comment: yours (given at the prompt now, or earlier for this release and kept in
    # ripflow.json), else MusicBrainz's
    comment_typed = title_comment is not None          # typed at the prompt this run
    if album and title_comment is None and not rip:
        kept = albumstate.load(src_dir).get(TITLE_COMMENT) or {}
        if kept.get("release") == album.mbid and isinstance(kept.get("text"), str):
            title_comment = kept["text"]
    if album and title_comment is not None:
        new_title = f"{album.bare_title} {title_comment}" if title_comment else album.bare_title
        if new_title != album.title:
            say(f"  your title comment: {album.title} -> {new_title}")
        album = ident.album = dataclasses.replace(album, title=new_title)
    have_tags = not rip and all(i.tag("ALBUM") and i.tag("TITLE") for i in flacs)
    unknown = False
    if album:
        artist, title, year = album.artist, album.title, (album.original_date or album.date)[:4]
        disc, disc_total, various = album.disc, album.disc_total, album.various
        albums = {discs_here[0]: album}
        if len(discs_here) > 1:
            # the folder's other discs must be the release's discs of the same numbers
            try:
                rel = mb.release(album.mbid)
            except (NetworkError, NotFound) as e:
                out.label = f"{artist} - {title}"
                out.problems.append(f"MusicBrainz could not be asked for the other discs ({e}) - album left untouched")
                return _finish(cfg, out, dry_run)
            others = {d: [infos[p].seconds for p in files if disc_of[p] == d] for d in discs_here[1:]}
            nums = {d: track_numbers([infos[p] for p in files if disc_of[p] == d]) for d in discs_here[1:]}
            media, wrong = other_discs(rel, others, cfg["musicbrainz"]["max_track_diff_seconds"], nums)
            if wrong:
                out.label = f"{artist} - {title}"
                for w in wrong:
                    say(f"  {w}")
                out.problems.append(f"the discs in this folder do not all fit release {album.mbid}: "
                                    + "; ".join(wrong) + " - album left untouched")
                return _finish(cfg, out, dry_run)
            for d, m in media.items():
                albums[d] = build_album(rel, m, cfg["musicbrainz"])
                # as identify() did for the first disc: the same punctuation, and the release
                # group's genres (looked up once)
                if cfg["tags"]["ascii_punctuation"]:
                    ascii_punctuation(albums[d])
                albums[d].genres = list(album.genres)
                if album.title != albums[d].title:                  # d = drop comment, kept for all
                    albums[d] = dataclasses.replace(albums[d], title=album.title)
            say(f"  discs in this folder: {', '.join(map(str, discs_here))} of {disc_total}, all from this release")
        isrc_notes: list[str] = []
        items = []
        for d in discs_here:
            alb = albums[d]
            mine = [p for p in files if disc_of[p] == d]
            seen = [v.upper().replace("-", "") for p in mine for v in dict.fromkeys(infos[p].tags.get("ISRC", []))]
            repeated = {v for v in seen if seen.count(v) > 1}
            numbering = list(range(1, len(mine) + 1))
            if len(mine) < len(alb.tracks):
                # tracks missing: each file is the release track of its own TRACKNUMBER (checked
                # against the lengths when the release was matched); the gap is reported, not filled
                numbering = track_numbers([infos[p] for p in mine]) or numbering
                gap = [k for k in range(1, len(alb.tracks) + 1) if k not in numbering]
                note = (f"disc {alb.disc}: track{'s' if len(gap) > 1 else ''} {', '.join(map(str, gap))} "
                        f"of {len(alb.tracks)} missing - the others were matched by track number")
                say(f"  {note}")
                out.problems.append(note)
            for n, p in zip(numbering, mine):
                items.append(Item(p, infos[p], n, alb.tracks[n - 1].title,
                                  _album_tags(cfg, alb, n, infos[p], discid if d == discs_here[0] else None,
                                              repeated, isrc_notes), alb.disc))
        for line in isrc_notes:
            say(f"  {line}")
        out.label = f"{artist} - {title}"
        out.release = album.mbid
    elif have_tags:
        f0 = flacs[0]
        artist, title = f0.tag("ALBUMARTIST", "ALBUM ARTIST", "ARTIST", default=naming["unknown_artist"]), f0.tag("ALBUM")
        year, disc, disc_total, various = f0.tag("DATE")[:4], lead_int(f0.tag("DISCNUMBER"), 1), \
            lead_int(f0.tag("DISCTOTAL", "TOTALDISCS"), 1), False
        items = [Item(p, i, lead_int(i.tag("TRACKNUMBER"), n), i.tag("TITLE"), None, disc_of[p])
                 for n, (p, i) in enumerate(zip(files, flacs), 1)]
        disc_total = max(disc_total, len(discs_here))
        out.label = f"{artist} - {title}"
        out.problems.append("no MusicBrainz match - kept the existing tags"
                            + (" (MusicBrainz unreachable, re-run later)" if ident.offline else ""))
    else:
        unknown = True
        artist = naming["unknown_artist"]
        title = rip.folder.name if rip else stamp
        year, disc, disc_total, various = "", 1, 1, False
        items = []
        for n, (p, i) in enumerate(zip(files, flacs), 1):
            tags = {"TITLE": [f"Track {n:02d}"], "ARTIST": [artist], "ALBUMARTIST": [artist],
                    "ALBUM": [title], "TRACKNUMBER": [str(n)], "TRACKTOTAL": [str(len(files))],
                    **_kept(cfg, i), **({"MUSICBRAINZ_DISCID": [discid]} if discid else {})}
            items.append(Item(p, i, n, f"Track {n:02d}", {k: v for k, v in tags.items() if v}))
        out.label = f"{artist} - {title}"
        out.problems.append("no MusicBrainz match - filed as Unknown"
                            + (" (MusicBrainz unreachable, re-run `ripflow process` on the folder later)"
                               if ident.offline else " (add the disc on MusicBrainz, then re-run "
                                                     "`ripflow process` on the folder)"))

    punct = ascii_punctuation if cfg["tags"]["ascii_punctuation"] else (lambda s: s)
    # names only: the tags keep their accents
    plain = (lambda s: ascii_name(punct(s))) if naming.get("ascii_filenames", True) else punct
    fields = {"albumartist": safe_field(plain(artist)), "album": safe_field(plain(title)),
              "year": year or "0000", "disc": disc}
    # ripped CDs go to [paths] ripped (by default the library), everything else to the library
    root = cfg["paths"]["ripped"] if rip else cfg["paths"]["library"]
    dest_dir = Path(root).joinpath(
        *[safe_component(part.format(**fields), is_dir=True) for part in naming["album_dir"].split("/")])
    pattern = naming["track_multidisc"] if disc_total > 1 else naming["track"]
    rows = [{**fields, "disc": it.disc, "track": it.track, "title": safe_field(plain(it.title)),
             "artist": safe_field(plain(it.info.tag("ARTIST") if it.tags is None
                                        else it.tags.get("ARTIST", [artist])[0]))} for it in items]
    max_path = naming.get("max_path", 259)
    if max_path:
        stems, cuts, fitted = fit_stems(pattern, rows, os.path.abspath(dest_dir), max_path,
                                        naming.get("min_name", 30))
    else:
        stems, cuts, fitted = [safe_component(pattern.format(**r)) for r in rows], {}, True
    targets = [dest_dir / (s + ".flac") for s in stems]
    # one disc of a set on its own gets per-disc names for its logs (dr-disc2.txt...)
    lone_disc = len(discs_here) == 1 and disc_total > 1
    out.dest = dest_dir
    say(f"\n== Destination ==\n  {dest_dir}")
    if cuts:
        say(f"  file names shortened to keep paths within {max_path} characters: "
            + ", ".join(f"{k} cut to at most {n}" for k, n in cuts.items() if k != "artist"))
    if not fitted:
        out.problems.append(f"some paths are still over {max_path} characters: the folder {dest_dir} "
                            "leaves too little room for the file names")
    for it, tgt in zip(items, targets):
        say(f"  {it.src.name}  ->  {tgt.name}")
    covers_managed = cfg["cover"]["enabled"] and not no_cover
    # Staging: the album is built in a temporary folder next to its destination and renamed into
    # place last (the final name also fixes letter case). Not for rips, not when the destination
    # folder already exists as another folder (disc 2 joining disc 1), and not when the source
    # folder also holds another disc's tracks.
    other_audio = any(p.is_file() and p.suffix.lower() in AUDIO and p not in files for p in src_dir.iterdir())
    stage_dir = dest_dir.parent / f".ripflow-tmp-{dest_dir.name}" \
        if not rip and not other_audio and (not dest_dir.exists() or _same(src_dir, dest_dir)) else None
    if stage_dir and stage_dir.exists():
        out.problems.append(f"{stage_dir} is left from an interrupted run - sort it out (it holds part of "
                            "an album), then run again; nothing was changed")
        out.dest = None
        return _finish(cfg, out, dry_run)
    track_list = [dict(src=it.src.stem, new=t.stem, track=it.track, disc=it.disc,
                       titles=[it.info.tag("TITLE"), it.title]) for it, t in zip(items, targets)]
    extras = [] if rip else plan_extras(cfg, src_dir, stage_dir or dest_dir, track_list, disc, covers_managed)
    subdirs = [d for d in sorted(src_dir.iterdir()) if stage_dir and d.is_dir()
               and not any(f.suffix.lower() in AUDIO for f in d.rglob("*") if f.is_file())]
    for d in subdirs:
        say(f"  folder: {d.name}")
    for f, t in extras:
        say(f"  extra: {f.name}" + (f"  ->  {t.name}" if t.name != f.name else ""))

    conflicts = [t for it, t in zip(items, targets) if t.exists() and not _same(it.src, t)]
    if len(set(targets)) != len(targets):
        conflicts.append(dest_dir / "(two tracks map to the same file name)")
    if conflicts:
        problem = (f"destination already has {len(conflicts)} of these files "
                   f"(e.g. {conflicts[0].name}) - nothing moved, source left in {src_dir}")
        if confirm and album and not rip and not dry_run:
            # most likely another copy of the album (an older pressing, a remaster) - a title
            # comment of its own gives this one its own folder and names
            print(f"\n  {problem.split(' - ')[0]}: {dest_dir}")
            if changes.ask_conflict() == "c":
                hint = _folder_comment(src_dir.name, album.title)
                return _process_album(cfg, mb, files, infos, move=move, dry_run=dry_run, forced_release=album.mbid,
                                      rip=rip, no_cover=no_cover, ignore_local_art=ignore_local_art,
                                      only_local_art=only_local_art, pin_local=pin_local, chooser=chooser, confirm=confirm,
                                      always_ask=always_ask, measured=measured, show_art=show_art, checks=checks,
                                      prefer_discid=prefer_discid, ndiscs=ndiscs,
                                      title_comment=changes.ask_comment(album.bare_title, _suffix_of(album), hint))
        out.problems.append(problem)
        out.dest = None
        return _finish(cfg, out, dry_run)
    # adding to a folder that holds other tracks needs a yes (asked below, after the table); with
    # nobody to ask, the album is left where it is
    merge = "" if rip or _same(src_dir, dest_dir) else _other_tracks(dest_dir, items, album)
    if merge and not confirm and not dry_run:
        out.problems.append(f"{merge} - nothing moved; run with --ask to choose")
        out.dest = None
        return _finish(cfg, out, dry_run)
    if dry_run:
        say("\n(dry run - nothing was changed)")
        return _finish(cfg, out, dry_run)

    # 4. cover art -------------------------------------------------------------
    cover = animated = None
    # identify the album at the stores by barcode first, then by name, track count and edition
    product = dict(barcode=album.barcode if album else flacs[0].tag("BARCODE", "UPC"),
                   edition_note=album.disambiguation if album else "")
    # album memory (ripflow.json): the destination's own, or the source's when it has none yet
    # (a rip's staging folder holds only the note above, which is added again below)
    memory = albumstate.load(dest_dir) or ({} if rip else albumstate.load(src_dir))
    learned: dict = {}
    # you chose the album's own cover file before (l): only that, and no animated cover from
    # Apple Music, whose match gave the wrong artwork (--ignore-local-art looks online again)
    pinned = (memory.get(COVER_CHOICE) or {}).get("source") == "local" and not ignore_local_art
    pin_typed = pin_local                              # l pressed this run
    if pinned or pin_local:
        only_local_art = pin_local = True
    ask_now = confirm and not dry_run
    make_animated = None
    renamed: list[str] = []
    parked: str | None = None
    keep_anim: Path | None = None          # an existing animated cover.webp to keep
    anim_plan = "not looked for"
    if cfg["cover"]["enabled"] and not no_cover and (not unknown or only_local_art):
        found: dict = {}
        # with --ask these renames wait for your answer; now they are only described
        renamed = migrate_legacy_names(dest_dir, cfg, dry_run=ask_now) if dest_dir.is_dir() else []
        parked = park_static_webp(dest_dir, cfg, dry_run=ask_now) if dest_dir.is_dir() else None
        cover, notes = find_cover(cfg, artist=artist, album=title, various=various, ntracks=len(items),
                                  mbid=album.mbid if album else "", group_id=album.group_id if album else "",
                                  local_dirs=[] if ignore_local_art else [dest_dir, src_dir],
                                  embedded_from=None if ignore_local_art else files[0],
                                  only_local=only_local_art, found=found,
                                  keep_local_at=0 if ignore_local_art else cfg["cover"].get("keep_local_at", 0),
                                  **product)
        if pinned:
            say("  the local cover file is used: you chose it before (ripflow.json; --ignore-local-art looks online)")
        say("\n== Cover art ==")
        for line in renamed + ([parked] if parked else []):
            say(f"  {line}")
        for n in notes:
            say("  " + n)
        if cover is None:
            out.problems.append(f"no cover art of at least {cfg['cover']['min_size']}px found")
        else:
            say(f"  chosen: {cover.source} {cover.width}x{cover.height}")
        # Apple Music's animated cover -> cover.webp. An existing animated one (in the library
        # folder, or brought from the source folder) is kept unless --ignore-local-art, or it
        # is over the size limit and Apple Music has a new one.
        if not ignore_local_art:
            keep_anim = next((c for c in dict.fromkeys([dest_dir / "cover.webp", src_dir / "cover.webp"])
                              if is_animated(c)), None)
        too_big = oversized_animation(keep_anim, cfg) if keep_anim else 0.0
        wants_anim = cfg["cover"]["animated"] and not only_local_art and not unknown
        seen = memory.get("animated_cover") or {}
        if wants_anim and not keep_anim and not ignore_local_art and seen.get("result") in albumstate.NO_ANIMATION:
            # Apple Music had none when last asked (`covers --recheck` or --ignore-local-art asks again)
            wants_anim = False
            anim_plan = f"none ({seen['result']}, checked {seen.get('checked', '?')})"
        if wants_anim:
            anim_plan = (f"made again from Apple Music (the existing one is {too_big:.1f} MB)" if too_big else
                         "keep the existing cover.webp" if keep_anim else
                         "looked for on Apple Music" + (" after you confirm" if ask_now else ""))
        elif keep_anim:
            anim_plan = "keep the existing cover.webp"

        def make_animated():
            def tell(line: str, warn: bool = False) -> None:   # report and console
                say(f"  {line}")
                (log.warning if warn else log.info)("%s", line)
            if not wants_anim:
                return None
            if keep_anim and not too_big:
                tell("animated cover: keeping the existing cover.webp")
                return None
            if too_big:
                tell(f"animated cover: the existing cover.webp is {too_big:.1f} MB, over the "
                     f"{cfg['cover']['animated_max_mb']:g} MB limit - making it again")
            storefront = cfg["cover"]["itunes_country"].lower()
            stored = memory.get("apple") or {}
            known = stored.get("album_id") if stored.get("storefront") == storefront and not ignore_local_art else None
            apple_id = found.get("apple_album_id") or known or apple_album_id(
                cfg, artist=artist, album=title, various=various, ntracks=len(items), **product)
            made, result = None, None
            if not apple_id:
                result = "album not found on Apple Music"
                tell(f"animated cover: {result}")
            else:
                learned["apple"] = {"album_id": apple_id, "storefront": storefront}
                try:
                    made = animated_cover(cfg, apple_id)
                    result = "created" if made else "no animated cover on Apple Music"
                    if made:
                        say(f"  {made.note}")        # animated_cover() logged it already
                    else:
                        tell(f"animated cover: {result}" + (" (keeping the existing cover.webp)" if too_big else ""))
                except (AnimatedUnavailable, NetworkError, NotFound, OSError, subprocess.SubprocessError) as e:
                    tell(f"animated cover: could not check Apple Music ({e}) - will try again next time", warn=True)
            if result:
                learned["animated_cover"] = {"result": result, "checked": albumstate.today()}
            return made

        if not ask_now:
            animated = make_animated()

    # lyrics from LRCLIB, looked up now, written in step 6 ----------------------
    lyric_plan = _plan_lyrics(cfg, items, targets, extras, stage_dir or dest_dir, memory, disc, artist, title, say) \
        if cfg["lyrics"]["enabled"] and not (unknown and not have_tags) else None
    dropped_plain = []
    if lyric_plan:
        dropped_plain = [f for f, t in extras if t in lyric_plan.drop]
        extras[:] = [(f, t) for f, t in extras if t not in lyric_plan.drop]   # plain .txt now hidden
        if lyric_plan.memory:
            learned["lyrics"] = lyric_plan.memory

    # Dynamic range / ReplayGain already on every track of an existing album: kept, not measured again
    # (review without --rescan). A fresh rip always measures.
    tagged = lambda *keys: bool(items) and all(it.info.tag(k) for it in items for k in keys)
    # Not when joining tracks already in another folder (disc 2 after disc 1 was filed): the album
    # values have to be worked out over all of them.
    joining = not _same(src_dir, dest_dir) and dest_dir.is_dir() and any(dest_dir.glob("*.flac"))
    may_keep = measured == "keep" and rip is None and not joining
    keep_dr = (may_keep and cfg["dr"]["enabled"]
               and tagged("DYNAMIC RANGE", "ALBUM DYNAMIC RANGE"))
    keep_rg = (may_keep and cfg["rsgain"]["enabled"]
               and tagged("REPLAYGAIN_TRACK_GAIN", "REPLAYGAIN_ALBUM_GAIN"))

    # --ask: show everything that is about to change and wait for your answer ---------
    if ask_now:
        embed_state = _embed_check(files, cover)
        rows = _change_rows(cfg, src_dir, dest_dir, files, items, targets, extras, move, cover,
                            renamed + ([parked] if parked else []), anim_plan, no_cover, embed_state,
                            measured=measured, keep_dr=keep_dr, keep_rg=keep_rg)
        if lyric_plan:
            rows.append(("lyrics", lyric_plan.before, lyric_plan.after))
        print(f"\n== Proposed changes: {out.label} ==")
        if album:
            facts = [x for x in (album.country, album.date, album.media, ", ".join(album.labels[:2]),
                                 album.barcode and f"barcode {album.barcode}") if x]
            print(f"MusicBrainz: {album.title} ({' | '.join(facts)})  found by: {ident.method}\n"
                  f"             https://musicbrainz.org/release/{album.mbid}")
        else:
            print("MusicBrainz: no match" + (" (unreachable)" if ident.offline else ""))
        if always_ask and album:
            _print_overview(cfg, album, items, targets, final_dest=dest_dir, title_comment=title_comment,
                            pinned=pin_local)
        for p in out.problems:
            print(f"Attention: {p}")
        same_embed = cover is not None and embed_state[0]
        def _no_change() -> Outcome:
            out.decision = "unchanged"
            out.dest = src_dir                 # nothing was filed anywhere
            log.info("No changes needed: %s", out.label)
            # what you just chose (c, l) is what the album already has - named or given its cover
            # before ripflow remembered such choices: note it in ripflow.json so later runs keep
            # it. No other file is touched.
            note = {}
            if comment_typed and album:
                note[TITLE_COMMENT] = {"text": title_comment, "release": album.mbid}
            if pin_typed and not pinned:
                note[COVER_CHOICE] = {"source": "local", "chosen": albumstate.today()}
            have = albumstate.load(src_dir)
            note = {k: v for k, v in note.items() if have.get(k) != v}
            if note and not dry_run:
                albumstate.save(src_dir, {**have, **note})
                for k in note:
                    what = (f"title comment {title_comment or '(none)'}" if k == TITLE_COMMENT
                            else "the local cover file stays your choice")
                    log.info("Noted in ripflow.json: %s", what)
                    say(f"  noted in ripflow.json: {what}")
                say("\n  No changes needed - nothing else was written")
            else:
                say("\n  No changes needed - nothing was written")
            return _finish(cfg, out, dry_run)
        # (with always_ask - `process --ask`, `review --ask` - you are asked anyway)
        # only an album already in its library folder can be left alone: one anywhere else (e.g.
        # under [paths] ripped) still has to be copied or moved in, even with nothing else to change
        in_place = _same(src_dir, dest_dir)
        nothing = in_place and _nothing_to_change(rows, same_embed, cover)
        if not always_ask and nothing:
            return _no_change()
        print(changes.render(rows) if rows else "(no changes to tags, names or art)")
        summary = _change_summary(rows, same_embed, cover)
        unchanged_note = "none - y writes nothing" if in_place else \
            f"none to the album itself - y {'moves' if move else 'copies'} it into the library"
        print(f"Changes: {summary or unchanged_note}")
        art_shown = cfg["cover"]["enabled"] and not no_cover
        view = (lambda: _show_art(cfg, src_dir, dest_dir, files, cover, no_cover)) if art_shown else None
        if show_art and view:
            view()
        counts = {d: sum(1 for p in files if disc_of[p] == d) for d in discs_here}
        nums = {d: track_numbers([infos[p] for p in files if disc_of[p] == d]) for d in discs_here}
        # l: the cover found online (or embedded) looks wrong and the album's own image file is fine
        # (also when the local file already won: l then makes it stick, and stops the animated lookups)
        local_offer = bool(art_shown and not pin_local and cover is not None
                           and any(not is_animated(f) for f in local_still_files(cfg, [dest_dir, src_dir])))
        answer = changes.ask(view, check=lambda mbid: release_fits(mb, mbid, counts, nums), comment=bool(album and not rip),
                             local=local_offer)
        if answer == "l":
            # the same release again, cover from the local file only (as --only-local-art):
            # new table, new question
            return _process_album(cfg, mb, files, infos, move=move, dry_run=dry_run,
                                  forced_release=album.mbid if album else forced_release,
                                  rip=rip, no_cover=no_cover, ignore_local_art=False,
                                  only_local_art=True, pin_local=True, chooser=chooser, confirm=confirm,
                                  always_ask=always_ask, measured=measured, show_art=show_art, checks=checks,
                                  prefer_discid=prefer_discid, ndiscs=ndiscs, title_comment=title_comment)
        if answer == "c":
            # the same release again, with the title comment you type (blank = none): new table,
            # new question
            hint = _folder_comment(src_dir.name, album.title)
            return _process_album(cfg, mb, files, infos, move=move, dry_run=dry_run, forced_release=album.mbid,
                                  rip=rip, no_cover=no_cover, ignore_local_art=ignore_local_art,
                                  only_local_art=only_local_art, pin_local=pin_local, chooser=chooser, confirm=confirm, always_ask=always_ask, measured=measured,
                                  show_art=show_art, checks=checks, prefer_discid=prefer_discid, ndiscs=ndiscs,
                                  title_comment=changes.ask_comment(album.bare_title, _suffix_of(album), hint))
        if answer.startswith("id:"):
            # the release you pasted, used like --release: no search for others
            return _process_album(cfg, mb, files, infos, move=move, dry_run=dry_run, forced_release=answer[3:],
                                  rip=rip, no_cover=no_cover, ignore_local_art=ignore_local_art,
                                  only_local_art=only_local_art, pin_local=pin_local, chooser=chooser, confirm=confirm, always_ask=always_ask, measured=measured,
                                  show_art=show_art, checks=checks, prefer_discid=prefer_discid, ndiscs=ndiscs,
                                  turned_down=album.mbid if album else "(no match)")
        if answer == "n":
            if chooser is None:
                print("  (no release prompt available here, so the album is skipped)")
                answer = "s"
            else:
                return _process_album(cfg, mb, files, infos, move=move, dry_run=dry_run, forced_release=None,
                                      rip=rip, no_cover=no_cover, ignore_local_art=ignore_local_art,
                                      only_local_art=only_local_art, pin_local=pin_local, chooser=chooser, confirm=confirm, always_ask=always_ask, measured=measured,
                                      show_art=show_art, repick=True, checks=checks, prefer_discid=prefer_discid,
                                      ndiscs=ndiscs,
                                      turned_down=album.mbid if album else "(no match)")
        if answer == "s":
            out.decision = "skipped"
            say("\n(skipped at your request - nothing was changed)")
            return _finish(cfg, out, dry_run)
        if nothing:
            return _no_change()               # y with nothing to change: nothing is written
        if merge:
            print(f"\n  {merge}")
            choice = changes.ask_merge(comment=bool(album))
            if choice == "c":
                hint = _folder_comment(src_dir.name, album.title)
                return _process_album(cfg, mb, files, infos, move=move, dry_run=dry_run, forced_release=album.mbid,
                                      rip=rip, no_cover=no_cover, ignore_local_art=ignore_local_art,
                                      only_local_art=only_local_art, pin_local=pin_local, chooser=chooser,
                                      confirm=confirm, always_ask=always_ask, measured=measured,
                                      show_art=show_art, checks=checks, prefer_discid=prefer_discid,
                                      ndiscs=ndiscs,
                                      title_comment=changes.ask_comment(album.bare_title, _suffix_of(album), hint))
            if choice == "s":
                out.problems.append(f"{merge} - skipped for now")
                out.dest = None
                return _finish(cfg, out, dry_run)
        out.decision = "applied"
        say("\n  you confirmed the changes")
        if cfg["cover"]["enabled"] and not no_cover and (not unknown or only_local_art) and dest_dir.is_dir():
            for line in migrate_legacy_names(dest_dir, cfg) + [x for x in [park_static_webp(dest_dir, cfg)] if x]:
                say(f"  {line}")
        if make_animated:
            animated = make_animated()

    # 5. dynamic range (measured now, written with the other tags) --------------
    # A set of several discs is one album: ALBUM DYNAMIC RANGE is over every disc's tracks (like
    # rsgain's album gain over the folder), while each disc keeps a log of its own (dr-discN.txt).
    dr_rows, other_discs_dr = None, []
    if keep_dr:
        say("\n== Dynamic range ==\n  tags kept, not measured again (review --rescan measures them again)")
        _carry_tags(items, lambda k: k in changes.MEASURED)
    elif cfg["dr"]["enabled"]:
        try:
            album_dr, track_drs = measure_album(flacs, pick_decoder(cfg), cfg["verify"]["jobs"])
            dr_rows = list(zip([t.name for t in targets], track_drs, [it.disc for it in items]))
            set_values = [t.dr for t in track_drs]
            our_discs = {it.disc for it in items}
            if disc_total > 1:
                # the set's other discs already in the album folder (a rip of disc 2 joining disc 1)
                ours = {p.resolve() for p in [*targets, *(it.src for it in items)]}
                for f in sorted(dest_dir.glob("*.flac")) if dest_dir.is_dir() else []:
                    if f.resolve() in ours:
                        continue
                    info = read_info(f)
                    if lead_int(info.tag("DISCNUMBER"), 1) in our_discs:
                        continue                  # an old copy of one of our own tracks
                    value = lead_int(info.tag("DYNAMIC RANGE"), -1)
                    if value < 0:
                        value = measure_track(info, pick_decoder(cfg)).dr
                    set_values.append(value)
                    other_discs_dr.append((f, info))
                album_dr = int(round(sum(set_values) / len(set_values)))
            say(f"\n== Dynamic range ==\n  album DR{album_dr}"
                + (f" (all {len(set_values)} tracks of the set)" if other_discs_dr else "")
                + ": " + " ".join(f"DR{t.dr}" for t in track_drs))
            if cfg["dr"]["write_tags"]:
                for it, t in zip(items, track_drs):
                    it.tags = dict(it.tags if it.tags is not None else it.info.tags)
                    it.tags["DYNAMIC RANGE"] = [str(t.dr)]
                    it.tags["ALBUM DYNAMIC RANGE"] = [str(album_dr)]
        except ImportError:
            out.problems.append("dynamic range skipped: numpy is not installed (pip install numpy)")
        except Exception as e:
            out.problems.append(f"dynamic range measurement failed: {e!r}")

    if keep_rg:                               # the retag drops them: carry them into what step 6 writes
        _carry_tags(items, lambda k: k.startswith("REPLAYGAIN_"))

    # 6. file + tag ------------------------------------------------------------
    # Within the album's own folder a new name is a rename; copying would leave the old file beside it.
    in_place = _same(src_dir, dest_dir)
    moving = move or in_place
    # A move to another folder copies (and checks) everything first; the originals are deleted only
    # once the whole album is filed. A failure before that removes the copies again.
    checked = move and not in_place
    originals: list[Path] = []             # to delete at the end of a checked move
    created: list[Path] = []               # copies made by this run, removed again if it fails

    def relocate(a: str, b: str) -> None:
        if in_place:
            shutil.move(a, b)              # a rename within the album's own folder
            return
        if not Path(b).exists():
            created.append(Path(b))
        _copy_checked(a, b)
        if checked:
            originals.append(Path(a))

    def discard(f: Path) -> None:
        if checked:
            originals.append(f)
        else:
            f.unlink()

    final_dir = dest_dir
    try:
        if stage_dir:
            stage_dir.mkdir(parents=True)
            dest_dir = stage_dir                  # everything below is written here, renamed at the end
            targets = [stage_dir / t.name for t in targets]
        for d in subdirs:
            if in_place:
                shutil.move(str(d), str(stage_dir / d.name))
            else:
                shutil.copytree(str(d), str(stage_dir / d.name), copy_function=_copy_checked)
                if checked:
                    originals.append(d)
        dest_dir.mkdir(parents=True, exist_ok=True)
        for f, t in extras:
            if not f.exists():
                continue                          # renamed during this run (a parked cover); see below
            if t.exists():
                say(f"  extra not copied, {t.name} already exists in the destination")
                continue
            relocate(str(f), str(t))
        if lyric_plan:
            for path, text in lyric_plan.writes:
                if not path.exists():
                    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
            for path in lyric_plan.drop:
                if path.is_file() and path.parent == dest_dir:
                    path.unlink()             # plain lyrics that would hide the new synced ones
        for it, tgt in zip(items, targets):
            if not _same(it.src, tgt):
                relocate(str(it.src), str(tgt))
            if it.tags is not None or cover:
                write_tags(tgt, it.tags if it.tags is not None else it.info.tags,
                           picture=cover.embed if cover else None)
                after = read_info(tgt)
                if (after.md5, after.total_samples) != (it.info.md5, it.info.total_samples):
                    out.problems.append(f"header changed unexpectedly after tagging: {tgt.name}")
        if animated:
            write_replacing(dest_dir / "cover.webp", animated.webp)
        elif keep_anim and keep_anim.parent != dest_dir and not (dest_dir / "cover.webp").exists():
            # (an oversized one too, when no new one could be made: better than none)
            relocate(str(keep_anim), str(dest_dir / "cover.webp"))
            say("  animated cover.webp brought along from the source folder")
        if cover:
            say(f"  still cover {settle_still(dest_dir, cfg, cover.jpeg)}")
        if dr_rows and cfg["dr"]["write_tags"]:
            # the set's other discs get the set's album value too
            for f, info in other_discs_dr:
                if info.tag("ALBUM DYNAMIC RANGE") != str(album_dr):
                    write_tags(f, {**info.tags, "ALBUM DYNAMIC RANGE": [str(album_dr)]})
        if dr_rows and cfg["dr"]["write_log"]:
            if disc_total > 1:
                # one log per disc, each with that disc's own value
                for d in sorted({dd for _, _, dd in dr_rows}):
                    rows = [(n, t) for n, t, dd in dr_rows if dd == d]
                    write_dr_log(dest_dir / f"dr-disc{d}.txt", artist, title,
                                 int(round(sum(t.dr for _, t in rows) / len(rows))), rows)
                old = dest_dir / "dr.txt"             # a whole-set log from before: replaced by these
                if old.is_file():
                    old.unlink()
            else:
                write_dr_log(dest_dir / "dr.txt", artist, title, album_dr, [(n, t) for n, t, _ in dr_rows])

        if keep_dr and cfg["dr"]["write_log"] and not moving:
            for f in sorted(src_dir.iterdir()):
                if (f.name == "dr.txt" or fnmatch.fnmatchcase(f.name, "dr-disc*.txt")) and f.is_file() \
                        and not (dest_dir / f.name).exists():
                    shutil.copy2(f, dest_dir / f.name)

        # 7. ReplayGain (rsgain scans the whole album folder and writes its own tags) ---
        if keep_rg:
            say("\n== ReplayGain ==\n  tags kept, rsgain not run (review --rescan runs it again)")
        elif cfg["rsgain"]["enabled"]:
            exe = shutil.which(cfg["tools"]["rsgain"])
            if not exe:
                out.problems.append("rsgain not found - ReplayGain tags not written (set [tools] rsgain)")
            else:
                cmd = [exe, *[str(a).replace("{album}", str(dest_dir)) for a in cfg["rsgain"]["args"]]]
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=3600,
                                       stdin=subprocess.DEVNULL, cwd=dest_dir)
                    gained = sum(1 for t in targets if read_info(t).tag("REPLAYGAIN_TRACK_GAIN"))
                    say(f"\n== ReplayGain ==\n  rsgain exit code {r.returncode}; {gained}/{len(targets)} tracks tagged")
                    if r.returncode != 0 or gained != len(targets):
                        out.problems.append(f"rsgain did not tag every track (exit {r.returncode}): "
                                            + (r.stderr or r.stdout).strip()[-300:])
                except (OSError, subprocess.SubprocessError, FlacError) as e:
                    out.problems.append(f"rsgain failed: {e!r}")
        if rip and rip.log_path and rip.log_path.is_file():
            shutil.copy2(rip.log_path, dest_dir / ("rip.log" if disc_total == 1 else f"rip-disc{disc}.log"))
        if unknown and (discid or toc):
            lines = [f"discid={discid or toc.discid}"]
            if toc:
                lines += [f"toc={toc.toc_param}", "# To add this disc to MusicBrainz, open:", toc.attach_url]
            (dest_dir / "discid.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        elif (src_dir / "discid.txt").is_file() and move and not _same(src_dir, dest_dir):
            discard(src_dir / "discid.txt")
        # a ripped disc: its disc ID, exact TOC and the disc's own barcode, for later `process` runs
        discs = dict(memory.get(disclog.KEY) or {})
        if not rip:
            discs = disclog.carry_issues(discs, albumstate.load(src_dir), disc if len(discs_here) == 1 else None)
            if discs != (memory.get(disclog.KEY) or {}):
                learned[disclog.KEY] = discs
        if rip and rip.discid and rip.log_path and rip.log_path.is_file():
            rtoc, logged, mcn = disclog.from_cyanrip(disclog.read_text(rip.log_path))
            if rtoc and rtoc.discid == rip.discid:
                entry = disclog.DiscLog(rtoc, "rip.log" if disc_total == 1 else f"rip-disc{disc}.log",
                                        disc, mcn).entry(albumstate.today())
            else:
                entry = {"discid": rip.discid, "from": "rip", "recorded": albumstate.today()}
            discs[str(disc or 1)] = entry
            learned[disclog.KEY] = discs
        elif learned_disc and not disclog.stored(memory, learned_disc[0]):
            # read from the folder's rip log this time: record it for next time
            n = str(learned_disc[0])
            discs[n] = {**(discs.get(n) or {}), **learned_disc[1]}
            learned[disclog.KEY] = discs
        if rip:
            # this rip's verdict replaces whatever an earlier rip of the disc noted
            n = str(disc or 1)
            entry = {k: v for k, v in (discs.get(n) or {}).items() if k != disclog.ISSUES}
            if issues:
                entry[disclog.ISSUES] = issues
            if entry or n in discs:
                discs[n] = entry
                learned[disclog.KEY] = discs
        # a title comment you chose stays with the album for this release
        if album and title_comment is not None and not rip:
            learned[TITLE_COMMENT] = {"text": title_comment, "release": album.mbid}
        if pin_local and not rip:
            learned[COVER_CHOICE] = (memory.get(COVER_CHOICE) if pinned else None) or \
                {"source": "local", "chosen": albumstate.today()}
        unpinned = ignore_local_art and COVER_CHOICE in memory and not pin_local
        if unpinned:
            memory = {k: v for k, v in memory.items() if k != COVER_CHOICE}   # you looked online again
        # album memory: whatever the source folder knew, plus what was learned now
        if memory or learned or unpinned:
            albumstate.save(dest_dir, {**memory, **learned})
            if move and not _same(src_dir, dest_dir) and (src_dir / albumstate.FILE).is_file():
                discard(src_dir / albumstate.FILE)
        if not rip and not _same(src_dir, dest_dir):
            # the rip logs of an earlier `watch`/`rip` (rip.log, rip-disc2.log...) come along, copied
            # or moved like the tracks; they describe how the audio was read, which stays true
            for extra in sorted(src_dir.iterdir(), key=lambda f: natural_key(f.name)):
                name = extra.name.lower()
                if extra.is_file() and (name == "rip.log" or fnmatch.fnmatchcase(name, "rip-disc*.log")) \
                        and not (dest_dir / extra.name).exists():
                    relocate(str(extra), str(dest_dir / extra.name))
                    say(f"  rip log brought along: {extra.name}")
        if move and not _same(src_dir, dest_dir):
            for old in src_dir.glob("ripflow-report*.log"):  # it describes the files as they were
                discard(old)
        filed = True
        if stage_dir:
            filed = _settle_stage(cfg, out, src_dir, stage_dir, final_dir, moving, covers_managed, dropped_plain, say,
                                  originals if checked else None)
            dest_dir = final_dir
        elif checked:
            originals += dropped_files(cfg, src_dir)          # [files] drop
    except BaseException as e:
        if not in_place:                   # only copies to remove: the originals are all still there
            if stage_dir:
                shutil.rmtree(stage_dir, ignore_errors=True)
            else:
                for f in created:
                    f.unlink(missing_ok=True)
        if not isinstance(e, (OSError, FlacError)):
            raise
        out.problems.append(f"filing failed ({e}) - "
                            + ("sort out the folder by hand" if in_place else
                               f"the copies were removed, the originals are untouched in {src_dir}"))
        out.decision, out.dest = "", None
        return _finish(cfg, out, dry_run)
    if checked and filed:
        if stage_dir:
            _clear_source(out, src_dir, originals, say)
        else:
            for f in originals:
                f.unlink(missing_ok=True)
            if src_dir.is_dir() and not any(src_dir.iterdir()):
                src_dir.rmdir()
    if move:
        _remove_empty_parent(cfg, src_dir, say)
    out.album_report = dest_dir / (f"ripflow-report-disc{disc}.log" if lone_disc else REPORT)
    return _finish(cfg, out, dry_run)


LEFTOVERS = " (ripflow leftovers)"


def _copy_checked(src, dst) -> None:
    """Copy a file and read the copy back against the original."""
    shutil.copy2(src, dst)
    if not filecmp.cmp(src, dst, shallow=False):
        raise OSError(f"the copy of {Path(src).name} differs from the original")


def _other_tracks(dest_dir: Path, items, album) -> str:
    """Why filing into dest_dir needs a yes: it already holds tracks that are not simply other
    discs of this release. "" when there is nothing to ask about."""
    have = sorted(dest_dir.glob("*.flac")) if dest_dir.is_dir() else []
    ours = {it.disc for it in items}

    def other_disc(f: Path) -> bool:
        try:
            info = read_info(f)
        except (FlacError, OSError):
            return False
        return info.tag("MUSICBRAINZ_ALBUMID") == album.mbid and lead_int(info.tag("DISCNUMBER"), 1) not in ours

    if not have or (album and all(map(other_disc, have))):
        return ""
    return f"the folder already holds {len(have)} other track(s) (e.g. {have[0].name}): {dest_dir}"


def _clear_source(out, src_dir: Path, originals: list, say) -> None:
    """After a checked move: everything is in place, so delete the originals."""
    for f in originals:
        try:
            if f.is_dir():
                shutil.rmtree(f)
            else:
                f.unlink(missing_ok=True)
        except OSError as e:
            out.problems.append(f"copied, but could not delete the original {f.name} ({e})")
    _tidy_source(out, src_dir, say)


def _tidy_source(out, src_dir: Path, say) -> None:
    """Remove the emptied source folder, or rename it when it still holds something."""
    try:
        left = sorted(p.name for p in src_dir.iterdir())
        if not left:
            src_dir.rmdir()
            return
        spare = src_dir.with_name(src_dir.name + LEFTOVERS)
        n = 2
        while spare.exists():
            spare = src_dir.with_name(f"{src_dir.name}{LEFTOVERS[:-1]} {n})")
            n += 1
        src_dir.rename(spare)
        out.problems.append(f"files ripflow did not take are in {spare.name}: {', '.join(left[:5])}"
                            + (" ..." if len(left) > 5 else ""))
        say(f"  left in {spare}: {', '.join(left)}")
    except OSError as e:
        out.problems.append(f"could not tidy up {src_dir} ({e})")


def _remove_empty_parent(cfg: dict, src_dir: Path, say) -> None:
    """After a move took the album folder away, remove the folder that held it (the artist folder)
    if that is now empty. That one level only, and never the library, [paths] ripped or a drive."""
    try:
        parent = src_dir.resolve().parent
        roots = {Path(cfg["paths"][k]).resolve() for k in ("library", "ripped")}
        if src_dir.exists() or parent in roots or parent == parent.parent or any(parent.iterdir()):
            return
        parent.rmdir()
        say(f"  removed the empty folder {parent}")
    except OSError as e:
        log.warning("could not remove the folder above %s: %s", src_dir, e)


def _settle_stage(cfg, out, src_dir: Path, stage_dir: Path, final_dir: Path, moving: bool, covers_managed: bool,
                  dropped_plain: list, say,
                  originals: list | None = None) -> bool:
    """End of a staged run. Moving: what is left in the source folder is either remade in the new
    folder (covers, dr.txt, old reports... - deleted) or something ripflow did not take (lyrics
    that fit no track): then the source folder is renamed "<name> (ripflow leftovers)" for you
    to look at; otherwise it is removed. Then the new folder takes its final name.

    With `originals` (a checked move) nothing in the source is touched: what comes along is copied,
    and what is to be deleted is added to the list. False when the new folder could not be given
    its name, so the originals should stay."""
    if moving and src_dir.is_dir():
        # A file of the kind ripflow writes is deleted only when the new folder has its
        # replacement; otherwise (your own cover-static.webp, a cover.webp with --ignore-local-art
        # and nothing new...) it comes along. The still covers count as one: a new cover.jpg
        # replaces an old cover-static.jpg and the other way round.
        still = cfg["cover"]["animated_still_name"].lower()
        kinds = [g.lower() for g in GENERATED + ((GENERATED_COVERS + [still]) if covers_managed else [])]
        stills = {"cover.jpg", still, "cover orig.jpg"}
        drlog = lambda n: n == "dr.txt" or fnmatch.fnmatchcase(n, "dr-disc*.txt")
        made = {q.name.lower() for q in stage_dir.iterdir()}
        drop = set(dropped_files(cfg, src_dir))
        def delete(f: Path) -> None:
            if originals is None:
                f.unlink()
            else:
                originals.append(f)

        def bring(f: Path) -> None:
            if originals is None:
                shutil.move(str(f), str(stage_dir / f.name))
            else:
                _copy_checked(f, stage_dir / f.name)
                originals.append(f)

        for f in list(src_dir.iterdir()):
            n = f.name.lower()
            if not f.is_file() or (originals is not None and f in originals):
                continue
            if f in dropped_plain or f in drop:
                delete(f)                     # [files] drop, or plain lyrics now hidden
            elif any(fnmatch.fnmatchcase(n, g) for g in kinds):
                if n in made or (n in stills and stills & made) or (drlog(n) and any(map(drlog, made))):
                    delete(f)
                else:
                    bring(f)
            elif f.suffix.lower() not in AUDIO | {".lrc", ".elrc"} and n not in made:
                # anything else still here comes along too (e.g. renamed during this run, like a
                # still cover.webp parked as cover-static.webp); only audio and lyrics that fit
                # no track are left behind
                bring(f)
        if originals is None:
            _tidy_source(out, src_dir, say)
    for attempt in range(5):                  # Windows: a folder still open somewhere can't be renamed
        try:
            stage_dir.rename(final_dir)
            return True
        except OSError as e:
            if attempt == 4:
                out.problems.append(f"could not rename {stage_dir.name} to {final_dir.name} ({e}) - "
                                    f"the finished album is in {stage_dir}")
                say(f"  the finished album is in {stage_dir}")
                return False
            time.sleep(1 + attempt)


@dataclass
class LyricPlan:
    writes: list = field(default_factory=list)   # (path, text)
    drop: set = field(default_factory=set)       # plain .txt in the destination to remove / not bring
    memory: dict = field(default_factory=dict)   # ripflow.json "lyrics"
    before: str = ""
    after: str = "unchanged"


def _plan_lyrics(cfg, items, targets, extras, dest_dir, memory, disc, artist, album_title, say) -> LyricPlan:
    """Per track: what lyrics it has (files coming along or already there, embedded tags),
    and for tracks without synced lyrics, what LRCLIB has. Nothing is written here."""
    c = cfg["lyrics"]
    plan = LyricPlan()
    old = memory.get("lyrics") or {}
    recent = bool(old.get("checked")) and albumstate.days_since(old["checked"]) < int(c["recheck_days"])
    missing, instrumental = set(old.get("missing") or []), set(old.get("instrumental") or [])
    have_synced = have_plain = found_synced = found_plain = 0
    unreachable = False
    coming = {t.name.lower() for f, t in extras}
    say("\n== Lyrics ==")
    for it, tgt in zip(items, targets):
        key = f"{it.disc or 1}-{it.track}"
        files = {suf: dest_dir / (tgt.stem + suf) for suf in lyrics.SYNCED + lyrics.PLAIN}
        exists = {suf for suf, p in files.items() if p.name.lower() in coming or p.exists()}
        tags = it.tags if it.tags is not None else it.info.tags
        emb_synced, emb_plain = lyrics.embedded({**it.info.tags, **tags})
        if exists & set(lyrics.SYNCED) or emb_synced:
            have_synced += 1
            missing.discard(key)
            continue
        plain_here = bool(exists & set(lyrics.PLAIN)) or emb_plain
        have_plain += plain_here
        if key in instrumental or (recent and key in missing):
            continue
        song = (tags.get("TITLE") or [it.title])[0]
        singer = (tags.get("ARTIST") or [artist])[0]
        secs = it.info.total_samples / it.info.sample_rate if it.info.sample_rate else 0
        if unreachable:
            continue
        hit, error = lyrics.safe_lookup(cfg, singer, song, album_title, secs)
        if error:
            say(f"  LRCLIB could not be asked ({error}) - lyrics left for next time")
            unreachable = True            # not recorded: asked again next time
            continue
        if hit is None:
            missing.add(key)
            say(f"  track {it.track}: nothing on LRCLIB")
        elif hit.instrumental:
            instrumental.add(key)
            missing.discard(key)
            say(f"  track {it.track}: instrumental ({hit.what})")
        elif hit.synced:
            plan.writes.append((files[".lrc"], hit.synced))
            found_synced += 1
            missing.discard(key)
            say(f"  track {it.track}: synced lyrics -> {files['.lrc'].name}  ({hit.what})")
            if c["remove_hidden_plain"] and ".txt" in exists:
                plan.drop.add(files[".txt"])
                say(f"    plain {files['.txt'].name} removed: it would hide the synced lyrics")
        elif hit.plain and not plain_here:
            plan.writes.append((files[".txt"], hit.plain))
            found_plain += 1
            missing.discard(key)
            say(f"  track {it.track}: plain lyrics only -> {files['.txt'].name}  ({hit.what})")
        else:
            missing.add(key)                  # only plain, and the track has plain already
    n = len(items)
    plan.before = f"{have_synced} synced, {have_plain} plain, of {n}"
    if found_synced or found_plain or plan.drop:
        plan.after = ", ".join(x for x in (found_synced and f"+{found_synced} synced",
                                            found_plain and f"+{found_plain} plain",
                                            plan.drop and f"{len(plan.drop)} plain removed") if x) + " (LRCLIB)"
    if missing != set(old.get("missing") or []) or instrumental != set(old.get("instrumental") or []) \
            or found_synced or found_plain:
        plan.memory = {"checked": albumstate.today(), "missing": sorted(missing), "instrumental": sorted(instrumental)}
    if have_synced == n:
        say("  every track has synced lyrics")
    return plan


def _current_still(cfg: dict, *folders: Path) -> Path | None:
    """The still cover image already in the album folder, if any."""
    still = cfg["cover"]["animated_still_name"]
    names = ["cover.jpg", still, "cover orig.jpg", "cover.png", Path(still).stem + ".webp", "folder.jpg", "front.jpg"]
    return next((f / n for f in dict.fromkeys(folders) for n in names if (f / n).is_file()), None)


def _embedded(path: Path) -> bytes | None:
    try:
        return read_picture(path)
    except (FlacError, OSError):
        return None


def _embed_check(files, cover) -> tuple[bool, str]:
    """Is the art embedded in every track already what ripflow would embed? Byte-identical, or
    the same picture at the same size in another encoding (embedded earlier by Picard or an older
    ripflow: decoded, the pixels differ only by compression noise) both count as the same - re-
    embedding would change nothing you can see. Returns (same, note for the --ask table)."""
    if cover is None:
        return True, ""
    want, ww, wh = cover.embed
    missing, other, recoded = 0, 0, 0
    for f in files:
        have = _embedded(f)
        if have == want:
            continue
        if have is None:
            missing += 1
        elif _looks_same(have, want, ww, wh):
            recoded += 1
        else:
            other += 1
    n = len(files)
    notes = ([f"missing in {missing} of {n}"] if missing else []) + \
        ([f"different in {other} of {n}"] if other else [])
    if recoded and not notes:
        notes = ["same picture, re-encoded"]
    return not (missing or other), ", ".join(notes)


def _looks_same(a: bytes, b: bytes, w: int, h: int) -> bool:
    """Same size, and the pictures match once decoded (mean difference per channel under 3 of
    255 at 64x64 - JPEG re-encoding noise, not a different image)."""
    try:
        from PIL import Image, ImageChops, ImageStat
        with Image.open(io.BytesIO(a)) as ia, Image.open(io.BytesIO(b)) as ib:
            if ia.size != (w, h) or ib.size != (w, h):
                return False
            sa = ia.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
            sb = ib.convert("RGB").resize((64, 64), Image.Resampling.BILINEAR)
        return max(ImageStat.Stat(ImageChops.difference(sa, sb)).mean) < 3
    except Exception:
        return False


def _change_rows(cfg, src_dir, dest_dir, files, items, targets, extras, move, cover, cover_renames,
                 anim_plan, no_cover, embed_state=(True, ""), measured="default", keep_dr=False,
                 keep_rg=False) -> list[tuple[str, str, str]]:
    """What --ask shows: (what, before, after) for everything this run is about to change."""
    rows: list[tuple[str, str, str]] = []
    if _same(src_dir, dest_dir):
        verb = "renamed in place"
    else:
        verb = "moved to " if move else "copied to "
        lib = Path(cfg["paths"]["library"])
        where = f"<library>{os.sep}{dest_dir.relative_to(lib)}" if lib in dest_dir.parents else str(dest_dir)
        rows.append(("folder", str(src_dir), verb + where))
    for n, (it, tgt) in enumerate(zip(items, targets), 1):
        if it.src.name != tgt.name:
            rows.append((f"file #{n}", it.src.name, tgt.name))
    for f, t in extras:
        rows.append(("extra file", f.name, t.name if t.name != f.name else "brought along"))
    for f in dropped_files(cfg, src_dir):
        rows.append(("dropped file", f.name, "DELETED ([files] drop)" if move or _same(src_dir, dest_dir)
                     else "left behind ([files] drop)"))
    if not _same(src_dir, dest_dir):
        for f in sorted(src_dir.glob("*.log"), key=lambda f: natural_key(f.name)):
            if f.name.lower() == "rip.log" or fnmatch.fnmatchcase(f.name.lower(), "rip-disc*.log"):
                rows.append(("rip log", f.name, "brought along"))
    rows += changes.tag_rows([it.info.tags for it in items], [it.tags for it in items])
    if cfg["cover"]["enabled"] and not no_cover:
        current = _current_still(cfg, src_dir, dest_dir)
        old = current.read_bytes() if current else None
        before = f"{current.name} {changes.picture_size(old)}" if current else changes.NONE
        if cover is None:
            rows.append(("cover image", before, "unchanged (no new cover found)"))
        else:
            same = " (the same image)" if old == cover.jpeg else ""
            rows.append(("cover image", before, f"{cover.source} {cover.width}x{cover.height}{same}"))
            ew, eh = cover.embed[1], cover.embed[2]
            same_embed, embed_note = embed_state
            rows.append(("embedded art", changes.picture_size(_embedded(files[0]))
                         + (f" ({embed_note})" if embed_note else ""),
                         "unchanged" if same_embed else f"{ew}x{eh} from the cover image, in every track"))
        for line in cover_renames:
            rows.append(("cover files", "", line.replace("would be ", "")))
        rows.append(("animated cover", "cover.webp" if (src_dir / "cover.webp").exists()
                     or (dest_dir / "cover.webp").exists() else changes.NONE, anim_plan))
    if cfg["dr"]["enabled"]:
        old_dr = items[0].info.tag("ALBUM DYNAMIC RANGE") if items else ""
        rows.append(("dynamic range", f"DR{old_dr}" if old_dr else changes.NONE,
                     changes.TAGS_KEPT if keep_dr else "measured again after you confirm"
                     if old_dr and measured == "force" else "measured after you confirm"))
    if cfg["rsgain"]["enabled"]:
        old_rg = items[0].info.tag("REPLAYGAIN_ALBUM_GAIN") if items else ""
        rows.append(("ReplayGain", old_rg or changes.NONE,
                     changes.TAGS_KEPT if keep_rg else "rsgain runs again after you confirm"
                     if old_rg and measured == "force" else "rsgain runs after you confirm"))
    return rows


def _nothing_to_change(rows, same_embed: bool, cover) -> bool:
    """True when the --ask rows hold nothing that would change the album itself. Says nothing
    about where the album is: the caller checks that it is already in its destination."""
    return all(_row_unchanged(r, same_embed, cover) for r in rows)


_KIND = {"cover image": "cover image", "embedded art": "embedded art", "cover files": "cover file names",
         "animated cover": "animated cover", "dynamic range": "dynamic range", "ReplayGain": "ReplayGain",
         "lyrics": "lyrics", "extra file": "extra file names", "dropped file": "dropped files"}


def _print_overview(cfg, album, items, targets, *, final_dest, title_comment, pinned) -> None:
    """What the album will look like, from MusicBrainz's data as ripflow writes it: album artist,
    album, release facts and the tracks - each track's title (and artist when it isn't the album
    artist), plus its file name when that differs from the title (ASCII names, sanitised
    characters). Shown before the --ask table so you can check it even when nothing changes."""
    lib = Path(cfg["paths"]["library"])
    try:
        where = "<library>" + os.sep + str(Path(final_dest).relative_to(lib))
    except ValueError:
        where = str(final_dest)
    first = items[0].tags if items and items[0].tags is not None else {}
    one = lambda k: ", ".join(first.get(k, [])) or "-"
    suffix = _suffix_of(album)
    print(f"Album artist: {one('ALBUMARTIST')}\nAlbum:        {one('ALBUM')}"
          + (f"   (comment {suffix}: {'yours' if title_comment is not None else 'from MusicBrainz'})" if suffix else ""))
    facts = [f"{k.title().replace('_', ' ')} {one(t)}" for k, t in
             (("date", "DATE"), ("label", "LABEL"), ("catalog", "CATALOGNUMBER"), ("barcode", "BARCODE"),
              ("genre", "GENRE"), ("type", "RELEASETYPE")) if one(t) != "-"]
    print("              " + " | ".join(facts))
    print(f"Folder:       {where}" + ("\nCover:        the local file (your choice)" if pinned else ""))
    album_artist = one("ALBUMARTIST")
    print("Tracks:")
    for it, tgt in zip(items, targets):
        t = it.tags if it.tags is not None else it.info.tags
        title, artist = ", ".join(t.get("TITLE", [])), ", ".join(t.get("ARTIST", []))
        num = f"{it.disc}-{it.track:02d}" if album.disc_total > 1 else f"{it.track:02d}"
        print(f"  {num:>5}  {title}" + (f"  -- {artist}" if artist and artist != album_artist else ""))
        if not tgt.stem.endswith(f" {title}"):
            print(f"         file: {tgt.name}")


def _change_summary(rows, same_embed: bool, cover) -> str:
    """One line under the table: the kinds of things that change ("file names, tags, embedded
    art"), readable whatever the table's cells were cut to."""
    kinds = []
    for what, before, after in rows:
        if what == "folder":
            # copying or moving it as it is isn't a change; a new name is
            last = lambda p: re.split(r"[\\/]", p.rstrip("\\/"))[-1]
            kind = "folder name" if last(before) != last(after) else None
        elif what == "dropped file":
            kind = "dropped files" if after.startswith("DELETED") else None
        elif _row_unchanged((what, before, after), same_embed, cover):
            kind = None
        else:
            kind = "file names" if what.startswith("file #") else _KIND.get(what, "tags")
        if kind and kind not in kinds:
            kinds.append(kind)
    return ", ".join(kinds)


def _row_unchanged(row, same_embed: bool, cover) -> bool:
    def unchanged(what: str, before: str, after: str) -> bool:
        if what in ("folder", "rip log"):
            return True
        if what == "dropped file":
            return True                       # stale only if something else changes; then it goes too
        if what == "extra file":
            return after == "brought along"
        if what == "cover image":
            return after.startswith("unchanged") or after.endswith("(the same image)")
        if what == "embedded art":
            return cover is None or same_embed
        if what == "animated cover":
            return not after.startswith(("looked for", "made again"))
        if what in ("dynamic range", "ReplayGain"):
            return before != changes.NONE and " again " not in after      # "again" = review --rescan
        if what == "lyrics":
            return after == "unchanged"
        return False                       # renamed files, tags, cover file renames
    return unchanged(*row)


def _show_art(cfg, src_dir, dest_dir, files, cover, no_cover) -> None:
    """Open a before/after picture of the cover art in the default image viewer. The embedded
    tile is the first track that has art; its caption says which track, and why there is none
    when no track has any (or a track could not be read)."""
    if no_cover or not cfg["cover"]["enabled"]:
        return
    current = _current_still(cfg, src_dir, dest_dir)
    embedded, caption, problems = None, "now: embedded - none in any track", []
    for n, f in enumerate(files, 1):
        try:
            embedded = read_picture(f)
        except (FlacError, OSError) as e:
            problems.append(f"{f.name}: {e}")
            continue
        if embedded:
            caption = f"now: embedded, track {n} of {len(files)}" + (f" (none in {n - 1 - len(problems)} before it)"
                                                                     if n - 1 - len(problems) > 0 else "")
            break
    for p in problems:
        print(f"  embedded art: could not read {p}")
    tiles = [(f"now: {current.name}" if current else "now: no cover file", current.read_bytes() if current else None),
             (caption, embedded),
             (f"new: {cover.source}" if cover else "new: none found", cover.jpeg if cover else None)]
    preview = changes.art_preview(tiles)
    if preview:
        print(f"  cover art before/after: {preview}")
        changes.open_file(preview)
    else:
        print("  (the art preview needs Pillow)")


def _finish(cfg: dict, out: Outcome, dry_run: bool) -> Outcome:
    out.report.append("\n== Result ==")
    out.report += [f"  ATTENTION: {p}" for p in out.problems] or ["  all good"]
    text = "\n".join(out.report) + "\n"
    if dry_run:
        print(text)
        return out
    reports = Path(cfg["paths"]["logs"]) / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    name = safe_component(f"{datetime.now():%Y-%m-%d %H.%M.%S} {out.label or out.source.name}", limit=150) + ".txt"
    (reports / name).write_text(text, encoding="utf-8")
    if out.album_report and out.album_report.parent.is_dir():
        try:                                   # the latest run's report, beside the files it describes
            out.album_report.write_text(text, encoding="utf-8")
        except OSError as e:
            log.warning("could not write %s: %s", out.album_report, e)
    where = out.dest or out.source
    log.info("%s -> %s (%s)", out.label or out.source.name, where,
             "OK" if out.ok else f"{len(out.problems)} issue(s)")
    for p in out.problems:
        attention(f"{where} :: {p}")
    return out
