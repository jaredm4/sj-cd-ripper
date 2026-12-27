# ripflow

Insert a CD, get verified, tagged, Jellyfin-ready FLACs. The same pipeline also works on
folders of FLACs you already have.

```
watch (daemon)        process <folder>
   | rip (cyanrip)         |
   +----------+------------+
              v
   integrity check -> MusicBrainz match -> cover art -> dynamic range -> tag + file
   -> ReplayGain (rsgain) -> <library>/<artist>/<album>/
```

## Setup (Windows)

1. **Python 3.11+**, then `pip install -r requirements.txt` (Pillow for cover art, numpy for dynamic range).
2. **cyanrip**: download `cyanrip-win64.exe` from https://github.com/cyanreg/cyanrip/releases
3. **flac**: https://xiph.org/flac/download.html (put `flac.exe` on PATH or set its path in the config).
   If flac is missing, ffmpeg is used for the integrity check instead.
4. **rsgain**: https://github.com/complexlogic/rsgain (on PATH, or set its path in the config).
5. Copy `ripflow.example.toml` to `ripflow.toml` and set `library`. Everything else is commented
   out and shows the default; uncomment what you need, at least the cyanrip path (if it is
   not on PATH) and `drive_offset` (the read offset EAC uses for your drive; without it
   AccurateRip will not match).

## Commands

Run from the folder that contains `ripflow.toml`. Ripped CDs are filed into `[paths] ripped`
if it is set, otherwise into `[paths] library`; everything else goes into the library. Setting
`ripped` to a local folder lets you rip there, check the results with
`python -m ripflow review` (add `--move` to empty it as you go), and file them
into a library that may be on another machine.

| Command | What it does |
|---|---|
| `python -m ripflow watch` | Waits for audio CDs. Rips, processes, ejects, waits for the next one. |
| `python -m ripflow rip` | Same, once, for the disc that is in the drive now. |
| `python -m ripflow process <folder> --dry-run` | Shows the MusicBrainz candidates, the pick, and the planned file names. Changes nothing. |
| `python -m ripflow process <folder> [--move]` | Runs the pipeline on existing FLACs. Copies into the library unless `--move`; an album already in its library folder is renamed in place. |
| `python -m ripflow process <folder> --release <mbid>` | Overrides the automatic release choice. |
| `python -m ripflow process <folder> --ignore-local-art` | Ignores existing `cover.jpg` / embedded art and searches online again. |
| `python -m ripflow process <folder> --only-local-art` | Uses only a `cover`/`folder`/`front` `.jpg`/`.png`/`.webp` in the album folder (newest file wins). No online lookup; embedded art is ignored and replaced with a fresh 600 px copy. |
| `python -m ripflow process <folder> --auto` | Never asks which release to use (see below). |
| `python -m ripflow process <folder> --ask [--show-art]` | Shows a before/after table of every change and asks first (see below). |
| `python -m ripflow discids <root> [--dry-run]` | Records the disc IDs found in rip logs (cyanrip, EAC, XLD, ripflow's own) in each album's `ripflow.json` (see below). |
| `python -m ripflow review [<root>] [--move] [--ask] [--rescan] [--include-skipped] [--include-completed] [--prefer-discid]` | Goes through an existing library album by album, asking before any change (`--ask`: at every album), remembering where it got to (see below). |
| `python -m ripflow covers <root> [--dry-run]` | Updates cover art across an existing library (see below). Audio files are not touched. |
| `python -m ripflow verify <root>` | Whole-library integrity scan (replaces `check_flac.sh`, same TSV idea). |

## Running headless

- Tray opens = finished, swap discs. With `eject = "success"` the tray stays shut when
  something needs a look.
- One beep = clean, three low beeps = an entry was added to `logs/ATTENTION.log`.
- A disc that did not rip cleanly (unverified, AccurateRip mismatch, failed, or a damaged file)
  is also noted in the album's `ripflow.json`, with the tracks concerned (`"rip_issues"` under
  `"discs"`). `review` warns about it before looking anything up and asks whether to proceed;
  answering no leaves the album to come up again. A later clean rip of the disc removes the note.
- `logs/ATTENTION.log` has one line per problem; `logs/reports/` has a full report per album
  (integrity, AccurateRip per track, every MusicBrainz candidate and which one won, cover source).
  The same report is saved in the album folder as `ripflow-report.log` (`ripflow-report-disc2.log`
  and so on for multi-disc sets), replaced on each run; `logs/reports/` keeps every run.
- If the tray closes itself on the same disc, it is recognised and not ripped again.

## Lyrics

`process` (and so `watch` and `review`) fetches lyrics from [LRCLIB](https://lrclib.net) and saves
them next to each track, where Jellyfin and Navidrome find them: `<track>.lrc` for synced
lyrics, `<track>.txt` for plain ones when that is all LRCLIB has. Each track is handled on its own:

- A track that already has synced lyrics - a `.lrc` / `.elrc` file, or time-stamped lyrics in
  its LYRICS tag - is left alone.
- A track with only plain lyrics still gets synced ones if LRCLIB has them; its plain `.txt` is
  then removed (`remove_hidden_plain`), since it would hide them.
- The search leaves the album out (`use_album = false`; editions are named in too many ways) and
  keeps only results within 15 s of the track's length (`duration_tolerance`), preferring synced
  lyrics, then the closest length, from the same artist.
- A track LRCLIB has nothing for is noted in `ripflow.json` (`"lyrics": {"missing": [...]}`) and
  asked again after `recheck_days` (30); one LRCLIB marks instrumental is not asked again.
- If LRCLIB cannot be reached, the album's remaining tracks are left for the next run.

The lookups happen before anything is written, so `--ask` / `review` show them as a row ("lyrics:
+7 synced (LRCLIB)"), and an album where nothing new turns up still counts as needing no changes.
Settings are under `[lyrics]`; `enabled = false` turns it off. A plain `.txt` named after a track
is brought along with it like a `.lrc`; other `.txt` files are not.

## Disc IDs

A disc ID read from the CD identifies it on MusicBrainz exactly. One worked out from the files'
lengths matches only when the disc has no hidden first track and no data track (Enhanced CD);
when MusicBrainz recognises a computed ID it is almost certainly right, but when it doesn't, that
proves little. So ripflow keeps the real one: after a rip, `ripflow.json` records each disc's
ID, its table of contents and, if cyanrip read one, the barcode the disc itself carries (never
a barcode taken from MusicBrainz):

    "discs": {"1": {"discid": "...", "toc": "1+12+257193+150+...", "mcn": "...",
                    "from": "rip.log", "recorded": "2026-11-25"}}

`process` and `review` use it first (before `discid.txt`, a `MUSICBRAINZ_DISCID` tag or an ID
computed from the files), after checking it fits the files, and treat the album as a CD rip.

A `MUSICBRAINZ_ALBUMID` tag in the files normally wins over the disc ID, so a release you once
picked by hand sticks. `--prefer-discid` (for `process` and `review`) turns that round: if
MusicBrainz knows the disc ID (recorded, from a tag, or computed from CD-style files), its
releases are used - ranked as usual, and listed for you when several fit equally well - and the
tag only when MusicBrainz knows no release for that disc ID. Use it to fix albums whose tag
points at the wrong release. While looking past the tagged release, the files' `BARCODE` and
`ASIN` tags (which came from that release) are not used as evidence; the barcode the disc itself
carries (its MCN, from `ripflow.json` or the folder's `rip.log`) always is, and beats a
`BARCODE` tag. Without a disc record in `ripflow.json`, `process` reads the folder's cyanrip
`rip.log` (and records it for next time).

For albums ripped before, `python -m ripflow discids <root>` reads the logs in each album folder
- cyanrip's `rip.log` / `rip-disc2.log`, ripflow's `discid.txt` and `ripflow-report*.log`
(only IDs read from a disc, not computed ones), and EAC or XLD logs (their "TOC of the
extracted CD" table, UTF-16 or not; an Enhanced CD's data track is left out as MusicBrainz
does) - checks that each fits the files (same number of tracks, each within 3 s), and records it
under its disc number. It never replaces a disc already recorded, and says when a log disagrees.
`--dry-run` only shows what it would record.

## When a web service does not answer

MusicBrainz, the stores and Apple Music sometimes fail for a moment. A request that fails in a
way that may pass (no connection, a timeout, the service busy or down) is logged - "musicbrainz.org
request failed (HTTP 503); waiting 10 s, retry 2 of 5" - and tried again after 5, 10, 20, 40
and 60 s. Only after that does ripflow give up on it. Change this under `[network]`
(`retries`, `retry_wait`).

## What gets checked

1. **Rip**: cyanrip reads with full cd-paranoia checking and computes AccurateRip v1/v2
   checksums. If cyanrip itself reports the disc as not found, ripflow looks the disc up in the
   AccurateRip database directly and compares cyanrip's checksums.
   cyanrip's own output goes into `cyanrip-console.txt` in the rip folder, and ripflow repeats
   its progress in the log (`[rip] output = "file"`). The other settings: `"console"` lets it
   print to the terminal, but cyanrip rips much slower while drawing its progress in a Windows
   console; `"capture"` passes it through a pipe, and on Windows cyanrip 0.9.3 then wrote only
   empty (0 byte) files for at least one disc while reporting every track as ripped. In every
   mode, empty files after a rip are reported as a failed rip.
   VERIFIED (all tracks match), UNVERIFIED (disc not in the database), SUSPECT (a track mismatched).
2. **Files** (fresh rips and existing FLACs): every FLAC is fully decoded; decoded sample count is
   compared with the header (catches truncation), decoder errors are captured, and the MD5 of
   the decoded audio is compared with the MD5 stored by the encoder.
   A file the decoder cannot open at all (often a path over Windows' 259 characters) is reported
   as CANT_OPEN, not TRUNCATED: its audio was not checked.
3. **After tagging**: header length and MD5 are re-read to confirm the audio was not touched.

## How a release is chosen

A disc ripped by ripflow is looked up by disc ID (text search only as a fallback). For
existing FLAC files, disc ID / track-length matches and a search on the existing artist and
album tags are pooled and ranked together. An existing `MUSICBRAINZ_ALBUMID` tag or
`--release` is used directly.

Ranking, most important first:

1. Barcode (`UPC`/`BARCODE` tag) or Amazon ASIN (from a `WWW`/`ASIN` tag) equal to the release's
2. Most tracks whose `ISRC` tag matches the release's recordings
3. Official before promo/bootleg
4. Not in `avoid_countries`
5. Explicit edition over clean (reversed when the files are tagged `Rating=Clean`)
   then, for existing files, as many discs as the album folder holds (a 1-disc release over a
   3-disc set that shares the same disc). This only changes which release is recommended: it
   never stops ripflow asking when releases otherwise fit equally well.
6. Format: CD first for ripped discs; Digital Media, then CD, for existing FLAC files
   (Enhanced CD, HDCD and similar count as CD)
7. `prefer_countries` order, then any other or no country
8. Has a barcode
9. Has front cover art on MusicBrainz
10. Most complete metadata (label, catalogue number, full date, packaging, ...)
11. Earliest date

The tag search drops edition notes such as "(Deluxe Version)" from the album title, because
MusicBrainz keeps those out of the title; the track count picks the right edition.

When `process` runs at a terminal and several releases fit the files equally well (same
barcode/ASIN result, same ISRC matches, same status and explicit/clean fit), it lists them and
asks: Enter takes the recommended one, a number picks another, `a` shows weaker candidates
too, a pasted release id or link uses that release, and `s` skips the album. `watch`, `rip`
and `process --auto` never ask.

### Checking changes first: `process --ask`

With `--ask`, `process` works out everything it would do, then stops before changing anything
and shows it as a table: the MusicBrainz release (with its link), the folder and each renamed
file, every tag that changes (old -> new; tags that differ per track such as MusicBrainz ids
are summed up, titles are listed per track), the cover image and embedded art it will use,
the animated cover, and the dynamic range and ReplayGain that are measured afterwards. Under the
table, one line names the kinds of things that actually change (`Changes: folder name, file
names, tags, embedded art`), since a narrow window cuts the table's cells short. Embedded art
that is the same picture at the same size, only encoded differently (embedded by another tool),
counts as unchanged; otherwise the row says how many tracks differ or lack art. Answer:

- `y` - go ahead
- `n` - wrong release: the release list comes up (ignoring the files' own MusicBrainz id tag),
  you pick another or paste a release link, and you get a new table
- `c` - change the album title's comment: add one ("Kill 'Em All" -> "Kill 'Em All (1995
  Remaster)", for a second copy of an album you keep), change it, or remove the one MusicBrainz
  gave ("Chronicle (Silver Disc Face, Made In Japan)" -> "Chronicle"). Type the text as you want it;
  brackets are added if you leave them out. Leave it blank for no comment. It goes into the ALBUM tag, the folder and the file names,
  and you get a new table. ripflow keeps it in the album's `ripflow.json` (for that release), so
  later runs use it instead of MusicBrainz's.
  If the album already has that comment (you named it by hand before, say), that is "No changes
  needed": ripflow only notes the comment in `ripflow.json` and touches no other file.
- `l` - use the album's own cover file: when the cover found (online, or embedded in a track) is
  worse than the cover/folder/front/cover-static image in the folder. The same release again,
  with the cover taken from that file only, as with `--only-local-art` (the newest such file
  wins); it becomes the still cover and the 600x600 art embedded in every track, and you get a
  new table to check (`v` shows it). The choice holds for `c`, `n` or a pasted release after it,
  and is kept in the album's `ripflow.json`: later runs (and `covers`) use the local file without
  asking the stores, and look for no animated cover either, since Apple's would belong to the
  same artwork you turned down; an existing one is kept. If the local cover is already in place,
  that is "No changes needed" and only `ripflow.json` is written. `--ignore-local-art` looks
  online again and, when you apply its result, forgets the choice. Offered when the folder has
  such a file.
- `s` - skip the album; nothing is changed. If every album was skipped, the exit code is 3.
- a release id or a MusicBrainz release link, pasted - use that release instead, without searching
  for others (it must have a disc with as many tracks as the files); you get a new table

- `v` - view the cover art: opens a before/after picture (the current cover file, the current
  embedded art, and the new cover) in your default image viewer, then asks again

When the album's names are already taken in the library by other files - usually another copy of
the same album, such as the original pressing beside a remaster - ripflow asks (`review`, and
`process --ask`) before giving up: `c` to give this copy a title comment, which puts it in its
own folder with its own names, or `s` to skip it for now. The current folder name's bracketed text
is shown as a hint ("(1995 remaster)").

`process --ask` asks every time, even when nothing would change, so you can still pick
another release or change the title comment. `review` passes over an album where nothing would
change (no renames, no tag changes, the same cover image and embedded art, dynamic range and
ReplayGain already measured, no animated cover to look for): the log says `No changes needed`
and nothing is written. This applies only to an album already in its library folder: one anywhere
else is still shown, and copied (or moved) in when you answer `y`. To be asked about such an album, run `process --ask` on it.

Anything else, or just Enter, asks again; upper or lower case both work. `--show-art` opens
that picture for every album without asking (`v` is not offered with `--no-cover`). Renaming old cover files and making an
animated cover wait for your `y`. If MusicBrainz cannot be reached, the album is left alone.

### Moving safely, and folders that already exist

`--move` into another folder copies everything first and reads each copy back against its
original; the originals are deleted only once the whole album is filed. If something fails before
that, the copies are removed and you can simply run it again.

If the album's folder already holds other tracks, `review` and `process --ask` ask before adding
to it: `m` adds the files, `c` gives your album a title comment (and so its own folder), `s` skips.
Other discs of the same release join without asking. Plain `process` leaves such an album where
it is. `watch` and `rip` are not affected.

### Going through a whole library: `review`

`python -m ripflow review <root>` finds every album folder under `<root>` (a library, one
artist, or one album; default `[paths] ripped`, or the library if that is not set) and processes each, one at a time, showing what would change and asking
before anything is written; an album already in its library folder with nothing to change is
passed with "No changes needed".
With `--ask` it stops at every album, unchanged ones too: first an overview of the album as
MusicBrainz's data will be written (album artist, album and whose title comment it is, date,
label, catalog number, barcode, genre, the folder, and every track's title - with its artist
when that isn't the album artist, and its file name when that differs from the title), then the
table and the usual question, so you can still change the comment (`c`), the cover (`l`, `v`)
or the release. `y` on an album in its library folder with nothing to change writes nothing. With
`--include-skipped` / `--include-completed` those albums are asked about too. An album folder is a folder with FLAC files and no folders with FLAC files below it;
FLAC files lying in an artist folder next to its album folders are not part of any album and
are ignored (listed at the start). An album folder that also holds other audio files (`.opus`,
`.mp3`, `.m4a`...) is left alone and not recorded, so it comes up again once it holds only
FLAC; `process` does the same, since it would see too few tracks to match the album and
would leave the other files behind. Files go to `[paths] library` as with `process` - copied,
unless `--move` (which also removes the artist folder if that leaves it empty) - so you can check the new folders before putting them in place of the old.

Your answer is saved in the album's `ripflow.json` (`"review": {"result": "applied",
"unchanged" or "skipped", "date", "release"}`), in the source folder and, when the album was filed, in the new
one too. A later run passes over albums you applied or skipped, and those that needed no changes
(`--include-completed` brings those back), so you can stop (Ctrl+C) and
carry on another time; `--include-skipped` brings the skipped ones back. Albums that stopped
on a problem are not recorded and come up again. If MusicBrainz stops answering, the review
stops so you can resume later. The cover options of `process` work here too (`--no-cover`,
`--ignore-local-art`, `--only-local-art`, `--show-art`), as does `--limit N`. `watch` ignores
all of this.

Releases not matched by disc ID must also have matching track lengths, and MusicBrainz must
know the length of at least half their tracks (a release without lengths proves nothing). For
existing files, releases that MusicBrainz finds by track lengths alone must also be by the
artist in the files' tags. A folder in
`Unknown/` that came from a ripflow rip keeps being treated as a CD rip.

No match: files go to `<library>/Unknown/<date time>/` as `Track 01...`, with a `discid.txt`
containing the disc ID and a link that adds the disc to MusicBrainz. Once it exists there:
`python -m ripflow process "<that folder>" --move`.

## File names

Defaults mirror the Picard naming preset:
`Artist/Album/Artist - Album - 01 Title.flac`, or `... - 1-01 Title.flac` when the release
has more than one disc. As in Picard, each of `* : < > ? | "` becomes `_`, and a leading
period becomes `_` (`_..And Justice for All`). Trailing periods stay on file names; on a
folder name a trailing period also becomes `_` (`P.O.D_`), because Windows cannot store it.

Names use plain ASCII letters (`[naming] ascii_filenames`, default on), as with Picard's "Replace
non-ASCII characters": `Cortége` -> `Cortege`, `Motörhead` -> `Motorhead`, `Æon` -> `AEon`,
`ß` -> `ss`. An accented name can be stored in two different byte forms, and Mac clients over
SMB can then stop finding it. Only the names change; the tags keep the accents. A character with
no ASCII form (Japanese, Cyrillic, runes) is kept as it is, where Picard would write `_`.

The album title includes the release's disambiguation comment, the grey text MusicBrainz shows
after the title (or the release group's comment when the release has none), with each word
capitalised: `Days of the New (Red Album)`, `The Art of Survival (Deluxe Edition)`. This keeps
same-named albums apart and is used in the tags, the file names and the cover art search. A
title that already contains the comment is left as it is, and a comment part that is one
of the texts in `[musicbrainz] title_comment_skip` is left out. These are whole matches, ignoring
case, spacing and brackets: "Explicit Lyrics", "clean version" and "[E]" go, "Clean Bandit
tribute" stays. The default list holds the usual explicit / clean / edited / censored wordings;
set your own list in `ripflow.toml` to change it (it replaces the default). Parts that only state
the audio format - "24-bit 48kHz", "24bit/96kHz", "16-Bit, 44.1 kHz", "24/96", "Hi-Res Audio",
"MQA" - are left out too (`title_comment_skip_formats = false` keeps them). Turn it off with
`title_comment = false`.

## Albums with several discs

All the discs in one album folder are one album, done in one pass: one release, one before/after
table, filed together. The release is identified from the lowest disc in the folder, and its
disc is the one with the same disc number (DISCNUMBER); every other disc in the folder must then
match the release's disc of its number - same number of tracks, and track lengths within
`max_track_diff_seconds` where MusicBrainz knows them. If one doesn't, the whole album is left
untouched and the report says which disc and why. A release pasted at the prompt is checked the
same way. A set of discs counts as one album for loudness: ALBUM DYNAMIC RANGE is the value
over every disc's tracks, the same on every disc, as rsgain's album gain is for the folder; each
disc still gets its own log (`dr-disc1.txt`, `dr-disc2.txt`...) with that disc's value. When a
rip adds disc 2 to a folder that has disc 1, the set's value is worked out again (from disc 1's
DYNAMIC RANGE tags) and written to disc 1's files too. Discs kept in their own subfolders
(`CD1/`, `CD2/`) are processed one subfolder at a time, each matched to the release's disc of its
number.

## Discs with tracks missing

A disc can have fewer files than the release has tracks - a download where one track was pulled
(licensing), say, or a lost file. ripflow accepts that only for a release you named: the one in
the files' `MUSICBRAINZ_ALBUMID` tag, one given with `--release`, or one pasted at the prompt -
never for a release found by search or disc ID, where a short disc fits too many things. Then:

- every file needs its own TRACKNUMBER, none repeated, each a track on that disc of the release;
- the lengths prove the numbering: MusicBrainz must know the length of at least half the files'
  tracks, and each must be within `max_track_diff_seconds`;
- each file gets the tags and name of its own track (track 8 stays 08, TRACKTOTAL stays the
  release's count), and the gap is not filled: the report says `disc 2: track 7 of 15 missing`.

Files without track numbers, or whose numbers disagree with the lengths, leave the album
untouched as before.

## Other files in the album folder

`process` brings along every other file in the album folder, and subfolders without audio
(such as `Scans/`) - `[files] extras`, default `*`. A file named after a track, such as its
`.lrc` lyrics, is renamed along with the track so players still find it. A lyric file whose
name no longer matches its track (say the tracks were converted and renamed by another tool) is
matched by the track number in its name, if its title also resembles that track's, or else by
a near-identical title; this is decided per file, so lyric files that still match keep their
match. A lyric file that fits no track stays behind (see below). Files ripflow makes itself are
made fresh rather than brought along: `cover.jpg` / `cover-static.jpg`, `dr.txt`, the report and
`discid.txt`. `ripflow.json`'s contents carry over, an animated `cover.webp` within the size limit
is kept rather than fetched again, a still `cover.webp` comes along as `cover-static.webp`, and
the rip logs of an earlier `watch` / `rip` come along too. With `--no-cover` the cover files come
along as they are. `.cue` files are copied as they are, so the track names inside them refer to
the old file names.

**Files that are not brought along: `[files] drop`** (default `album.nfo`, which Jellyfin writes
and would no longer describe a changed album). When copying, they are just left in the source.
**When moving (`--move`, or an album processed in its own folder) they are deleted from the
source folder, permanently** - not to the recycle bin. The `--ask` table lists them as "dropped
file ... DELETED" before you confirm. A dropped file alone never makes an album count as
changed: if nothing else would change, "No changes needed" applies and the file stays, since it
still describes the album. Set `drop = []` to keep everything.

**How an album is filed.** The new album is built in a temporary folder next to its destination
(`.ripflow-tmp-<album>`) and renamed to its final name last, which also fixes a change of
capitals that Windows would otherwise ignore. Copying (the default) leaves the source as it was.
Moving (`--move`, or an album processed in its own folder) moves the files in; afterwards the
old folder is removed if nothing is left in it. If something is - lyrics that fit no track, say -
it is renamed `<album> (ripflow leftovers)` for you to look at, and the report says so. A
`.ripflow-tmp-` folder left by an interrupted run stops the next run on that album until you
have sorted it out. Rips by `watch`, an album whose destination folder already exists (disc 2
joining disc 1), and a folder that also holds another disc's tracks are filed track by track as
before, without the temporary folder; there a file name that already exists is not overwritten.

## Tags

Typographic punctuation in MusicBrainz names is converted to ASCII in tags and file names
(`ascii_punctuation`), the same way Picard's "Convert Unicode punctuation characters to ASCII"
option does: `It’s` -> `It's`, `Battle‐Axe` -> `Battle-Axe`, `…And Justice` -> `...And Justice`.
The file-name rules then apply to the result, so a `"` becomes `_` and a leading `.` becomes `_`.

Artist names: a release can credit an artist under another name ("Offspring" for The
Offspring). With `[musicbrainz] standardized_artist_names` (default on), ARTIST, ALBUMARTIST and
the folder and file names use the artist's own MusicBrainz name instead, like Picard's "Use
standardized artist names", so all their albums land in one folder. Only for a credit of one
artist: "Electric Callboy feat. The Offspring" stays as credited, and so does a credit in Latin
letters for an artist whose own name is in another script ("Utada Hikaru", not "宇多田ヒカル").
ARTISTS and the sort names always use the artists' own names.

On a MusicBrainz match all existing tags are dropped except the `[tags] keep` list
(default: `ALBUM DYNAMIC RANGE`, `DYNAMIC RANGE`, `ISRC`, `LYRICS`, `UNSYNCEDLYRICS`,
`MUSICBRAINZ_DISCID`, `UPC`).

ISRCs: the code the disc carries (read while ripping) or the file already has is written, on
its own; a track without one gets the ISRCs MusicBrainz knows for its recording. Drives
sometimes misread a track's ISRC as the one before it, so a code the disc gives to two tracks
is kept only where MusicBrainz agrees or has none; elsewhere MusicBrainz's is used, and the
report says so.

### Animated covers

When Apple Music has an animated cover for the album, it is also saved as an animated
`cover.webp` next to `cover.jpg` (`animated`, on by default). This follows the approach of
[apple-music-animated-artworks](https://github.com/m8tec/apple-music-animated-artworks): the
album found by the iTunes search is looked up through the Apple Music web player's own
interface, and its video stream is converted with ffmpeg (which needs WebP support; the usual
Windows builds have it). That interface is not a documented public API, so it may stop working;
any failure is noted in the report and the rest of the album is processed as normal.

- Size: `animated_max_size` (default 1000 px), `animated_quality` (75), `animated_fps` (0 =
  source). Animated WebP files grow quickly; the report shows each file's size.
- File size limit: `animated_max_mb` (default 19; 0 = none). A cover over it is encoded again,
  one step at a time and keeping each earlier step: a lower frame rate (24, 15, then 12 fps),
  then lower quality (15 less each time, down to 30), then a smaller size (700, then 600 px),
  then round again, until it fits. The report says what was reduced.
- Speed: the WebP encoder uses one CPU core per encode. The cover is first encoded once with your
  settings (most fit); if it is too big, the smaller settings are encoded side by side,
  `animated_jobs` at a time (default: one fewer than your CPU cores, ~150 MB of memory each), and
  the first one in the order above that fits is kept - so it takes about two encodes' time, not
  nine. `animated_compression_level` (0-6, default 4) trades speed for size: 2 takes about half
  the time for files about 10% bigger. Covers under the limit are left as they are.
  The default sits just under Navidrome's limit: it will not read an image over 20 MB and shows
  its placeholder instead. Lower it if phones are slow to show animated covers.
- An existing `cover.webp` is kept, unless it is over the size limit (then it is made again, by
  `process` and by `covers`); `--ignore-local-art` makes a new one.
- A still (not animated) `cover.webp` is renamed to `cover-static.webp`, so it no longer competes
  with `cover.jpg`; it remains available as a still-cover source.
- Jellyfin and Navidrome show one album image, so the still cover can't sit beside the
  animation as `cover.jpg` (the server would pick either). When an animated `cover.webp` exists, the still
  is saved as `cover-static.jpg` (`animated_still_name`), a name neither server treats as album
  art; otherwise it is `cover.jpg`. Either way it is the image the embedded 600 px art is made
  from. Re-runs rename between the two as needed, and rename the earlier name `cover orig.jpg`.
- The embedded art is always the 600 px still, so players that read the files directly (and
  per-track art in Navidrome) still get a plain image.
- The still and embedded art always come from a still image, never the animation (unless
  nothing else is available, then its first frame is used).

### Updating a whole library: `covers`

`python -m ripflow covers D:\Music` walks the library and, for every album folder (one with a
`cover.jpg`, or with music files and no `folder.jpg`, which marks an artist folder):

- adds Apple Music's animated `cover.webp` where there is none yet and Apple has one
- finds a still cover where there is none, the same way `process` does (nothing found is fine)
- moves the still to `cover-static.jpg` when an animated cover exists, or back to `cover.jpg`
  when it does not

Artist and album come from the first track's tags (FLAC directly, other formats through
`ffprobe`), or from the folder names. What was learned is remembered in the album's `ripflow.json`
file (see below), so albums Apple has no animated cover for, or with no still cover anywhere,
are skipped next time (`--recheck` looks again). `--dry-run` looks
everything up but writes nothing; `--limit N` stops after N albums. Results go to the console
and to `logs/reports/<date> covers.tsv`.

Apple allows about 20 searches a minute, so iTunes searches are spaced 3 s apart
(`itunes_interval`) and each artist's album list is fetched once per run, so later albums by the
same artist need no search at all. The Apple Music lookup for an animated cover is spaced 1 s
(`apple_music_interval`). Albums whose `ripflow.json` already has the answer make no calls, so
there is nothing to wait for. Both settings go under `[cover]`; the summary shows how many calls
were made. Expect a few seconds per album; if Apple
starts refusing requests the run waits, then stops, and a re-run continues where it left off.

### Album memory: `ripflow.json`

Each album folder can hold a small `ripflow.json` file (JSON) with facts ripflow learned and does
not need to look up again: the album's Apple Music id, whether Apple has an animated cover, and
whether any still cover exists. It lives with the album, so it survives moving the library,
another machine or a fresh copy of ripflow. `process`, `watch` and `covers` read and update it;
it never holds log output. `review` adds its record of your answer there. Delete it to make
ripflow forget an album. (Versions before this
kept the cover memory in `logs/covers-state.json`; `covers` still reads that file once and
moves each album's entry into its `ripflow.json`, after which the old file can be deleted.)

## Dynamic range and ReplayGain

- Dynamic range uses the DR14 method (the one behind the foobar2000 DR Meter). It writes
  `DYNAMIC RANGE` and `ALBUM DYNAMIC RANGE` (plain numbers) and a `dr.txt` in the album folder
  (`dr-discN.txt` per disc for a set of several discs, whose album value covers the whole set).
  The log layout is similar to, not identical to, foobar's.
- ReplayGain runs last: `rsgain easy --output <album folder>` (arguments configurable).
- `review` does not measure again what an album already has: when every track has the dynamic range
  tags (and, separately, the ReplayGain tags), they are kept as they are and the before/after table
  says `Tags kept`; a missing set says `measured after you confirm` / `rsgain runs after you confirm`.
  The exception is tracks joining an album folder that already has others (disc 2 after disc 1 was
  filed): both are measured again, over the whole album.
  `review --rescan` measures dynamic range and runs rsgain again regardless (the table then says
  "again", and an album with nothing else to change is no longer passed over). `process` and
  `watch` always measure.

## Cover art

Primary sources (`sources`): an existing `cover/folder/front.jpg|png`, the art embedded in the
first track, and Apple (iTunes search API, the Apple Music catalogue). The largest image among
them wins, except that a local cover file of at least `keep_local_at` (1000 px) is kept
without asking the stores at all: store art is mostly 1000-1500 px, so asking again would mostly
cost time on a library-wide pass. Set it to 0 to always compare. Only when none of them has a
usable image are the `fallback_sources` tried: Cover Art Archive (original-size front image,
often a scan) and Deezer (1000 px).

Stores list every edition of an album under nearly the same name, so the store album is chosen
on signals that don't depend on naming, strongest first: its UPC equals the release's barcode
(looked up directly), then the same track count, then the same edition text (whatever is in
brackets or after " - " in the title, plus MusicBrainz's edition note), then how closely the
names match. Only the best-matching album's image is used, never a bigger image from another
edition; the report names the album used and the ones passed over.

An image must be at least `min_size` (600) and is scaled down to `max_size` (3000). Images
that are slightly off square are centre-cropped, never stretched; anything beyond
`max_aspect` is skipped. Apple and Deezer results are only considered when artist and album
names match closely. Output: `cover.jpg` plus a 600 px copy embedded in each track, which
replaces any art that was embedded before.

## Not tested yet

Written and tested without a CD drive or internet access. Tested: tagging, integrity check,
disc ID maths, release ranking, file placement, cover processing (with simulated API replies).
Needs a first real run: the cyanrip call and log parsing (based on a 0.9.3 log sample), live
MusicBrainz / Apple / Deezer responses, Windows disc detection and eject, the real rsgain,
and DR values against foobar2000 (compare on a few albums you have already measured). Linux disc
detection is a sketch.
