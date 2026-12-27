"""Small shared helpers: HTTP, text matching, filename sanitising."""
from __future__ import annotations

import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from difflib import SequenceMatcher


class NotFound(Exception):
    pass


class NetworkError(Exception):
    pass


log = logging.getLogger("ripflow")

# Audio file types ripflow recognises (it only processes .flac).
AUDIO = {".flac", ".mp3", ".m4a", ".aac", ".alac", ".ogg", ".oga", ".opus", ".wma", ".wav",
         ".aif", ".aiff", ".ape", ".wv", ".mpc", ".dsf", ".dff", ".tak"}

# Set from [network] in the config (config.load): how often a failed request is retried and the
# first pause; each later pause doubles, up to RETRY_MAX_WAIT seconds.
RETRIES = 5
RETRY_WAIT = 5.0
RETRY_MAX_WAIT = 60.0
_RETRYABLE = (429, 500, 502, 503, 504)


def http_get(url: str, ua: str, timeout: int = 30, retries: int | None = None, headers: dict | None = None) -> bytes:
    """GET a URL. A failure that may be temporary (no connection, a timeout, the service busy or
    down: HTTP 429/5xx) is logged and retried after a pause - `retries` times (default RETRIES),
    each pause twice the last - then NetworkError. 400/404 raise NotFound at once; other HTTP
    errors (401, 403...) raise NetworkError at once, for the caller to handle."""
    retries = RETRIES if retries is None else retries
    host = urllib.parse.urlsplit(url).netloc
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*", **(headers or {})})
        wait = min(RETRY_WAIT * 2 ** attempt, RETRY_MAX_WAIT)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                raise NotFound(url) from None
            if e.code not in _RETRYABLE:
                raise NetworkError(f"{url}: {e}") from None
            last: Exception = e
            after = (e.headers or {}).get("Retry-After", "")
            if after.strip().isdigit():
                wait = min(max(wait, float(after)), RETRY_MAX_WAIT * 2)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt == retries:
            break
        log.warning("%s request failed (%s); waiting %g s, retry %d of %d", host, _reason(last), wait,
                    attempt + 1, retries)
        time.sleep(wait)
    log.warning("%s: giving up after %d retries (%s)", host, retries, _reason(last))
    raise NetworkError(f"{url}: {last}")


def _reason(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return str(getattr(e, "reason", None) or e) or type(e).__name__


_EDITION = re.compile(
    r"\s*[\(\[][^\)\]]*\b(deluxe|remaster(ed)?|edition|version|expanded|bonus|explicit|clean|"
    r"anniversary|reissue|mono|stereo|disc \d+|cd ?\d+)\b[^\)\]]*[\)\]]", re.I)


def _punctuation_table() -> dict:
    """Unicode punctuation -> ASCII, mirroring MusicBrainz Picard's "Convert Unicode
    punctuation characters to ASCII" option, so names match a Picard-tagged library."""
    groups = {
        "'": "‘’‚‛′",
        '"': "“”„‟″〝〞",
        "-": "‐‑‒–—―﹘−•",
        "<<": "«《︽≪", ">>": "»》︾≫",
        "<": "‹〈︿", ">": "›〉﹀",
        "[": "⁅〔〘〚︹﹝", "]": "⁆〕〙〛︺﹞",
        "((": "｟⦅", "))": "｠⦆",
        "|": "︱︲∣", "||": "‖∥",
        "/": "⁄∕", "\\": "∖", "*": "⁎",
        ",": "︑﹑､", ".": "︒｡",
        "L": "Ŀ", "l": "ŀ",
        "": "­​",                      # soft hyphen, zero-width space: dropped
    }
    return {ord(ch): ascii_ for ascii_, chars in groups.items() for ch in chars}


_PUNCTUATION = _punctuation_table()


def ascii_punctuation(value):
    """Typographic punctuation -> ASCII: curly quotes, dashes, the ellipsis character (...),
    special spaces, ligatures and other compatibility forms. Works on a string, a list, or a
    dataclass (every string inside it, recursively); anything else is returned unchanged."""
    if isinstance(value, str):
        # NFKC handles the compatibility characters (ellipsis, odd spaces, ligatures, fullwidth forms)
        return unicodedata.normalize("NFKC", value).translate(_PUNCTUATION)
    if isinstance(value, list):
        return [ascii_punctuation(v) for v in value]
    if hasattr(value, "__dataclass_fields__"):
        for name in value.__dataclass_fields__:
            setattr(value, name, ascii_punctuation(getattr(value, name)))
    return value


# letters with no decomposition to an ASCII base, as in Picard's unaccent / replace_non_ascii
_ASCII_LETTERS = {
    "Æ": "AE", "æ": "ae", "Œ": "OE", "œ": "oe", "ß": "ss", "ẞ": "SS", "Ø": "O", "ø": "o",
    "Đ": "D", "đ": "d", "Ð": "D", "ð": "d", "Þ": "Th", "þ": "th", "Ł": "L", "ł": "l",
    "Ħ": "H", "ħ": "h", "ı": "i", "Ŧ": "T", "ŧ": "t", "Ŋ": "N", "ŋ": "n", "ĸ": "q",
    "×": "x", "÷": "-", "¡": "!", "·": "-", "°": "deg",
}


def ascii_name(text: str) -> str:
    """Accented and other Latin letters -> plain ASCII for file and folder names (Cortége ->
    Cortege, Motörhead -> Motorhead, Æon -> AEon), like Picard's "Replace non-ASCII characters",
    which keeps names stable on Mac clients over SMB (an accented letter can be stored in two
    byte forms there). Unlike Picard, a character with no ASCII form - Japanese, Cyrillic, runes
    - is kept as it is rather than becoming "_"; it is only stored in its composed form (NFC)."""
    out = []
    for c in unicodedata.normalize("NFC", text):
        if c.isascii():
            out.append(c)
        elif c in _ASCII_LETTERS:
            out.append(_ASCII_LETTERS[c])
        else:
            base = "".join(x for x in unicodedata.normalize("NFKD", c) if not unicodedata.combining(x))
            out.append(base if base and base.isascii() else c)
    return "".join(out)


def strip_edition(text: str, all_brackets: bool = False) -> str:
    """"Hell: The Sequel (Deluxe Version)" -> "Hell: The Sequel". MusicBrainz keeps edition
    notes out of the title, so they must go before searching."""
    out = (re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", text or "") if all_brackets else _EDITION.sub("", text or "")).strip()
    return out or (text or "").strip()


def norm(text: str) -> str:
    """Loose comparison form: no accents, punctuation, edition suffixes or leading 'the'."""
    text = _EDITION.sub("", text or "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower().replace("&", " and ")
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"^the ", "", text)


def similar(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    return 1.0 if a == b else SequenceMatcher(None, a, b).ratio()


_UNSAFE = re.compile(r'[*:<>?|"/\\\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_field(text: str) -> str:
    """A tag value on its way into a file name, the way MusicBrainz Picard does it:
    each of * : < > ? | " (and path separators) becomes an underscore."""
    return _UNSAFE.sub("_", str(text)).strip()


MIN_WORDS = 30              # cutting back to a whole word never leaves less than this
# Linux filesystems (and so many SMB servers) allow 255 BYTES of UTF-8 per name; NTFS and macOS
# count characters, which is never stricter. Room is left for ripflow's temporary names
# (".ripflow-tmp-<folder>", "<file>.ripflow-tmp") and the "._" files macOS may add beside a file.
FOLDER_BYTES = 255 - 13 - 2
STEM_BYTES = 255 - 12 - 2 - len(".flac")


def _cut(text: str, limit: int, floor: int = MIN_WORDS) -> str:
    """At most `limit` characters, ending on a whole word if that keeps at least `floor`."""
    if len(text) <= limit:
        return text
    space = text.rfind(" ", 0, limit + 1)
    head = text[:space] if space >= floor else text[:limit]
    trimmed = head.rstrip(" .,;-([{_")
    return trimmed if len(trimmed) >= floor else head.rstrip()


def safe_component(text: str, is_dir: bool = False, limit: int = 180,
                   max_bytes: int | None = None) -> str:
    """One finished folder or file name (without extension). As in Picard, a leading
    period becomes an underscore ("...And Justice for All" -> "_..And Justice for All").
    Trailing periods are kept on file names; on folder names a trailing period also
    becomes an underscore ("P.O.D." -> "P.O.D_"), since Windows cannot store it."""
    text = _cut(safe_field(text), limit)
    max_bytes = max_bytes or (FOLDER_BYTES if is_dir else STEM_BYTES)
    if len(text.encode("utf-8", "surrogatepass")) > max_bytes:
        fitting = text.encode("utf-8", "surrogatepass")[:max_bytes].decode("utf-8", "ignore")
        text = _cut(text, len(fitting))
    text = text.strip()
    if is_dir and text.endswith("."):
        text = text[:-1] + "_"
    if text.startswith("."):
        text = "_" + text[1:]
    if not text or text.upper().split(".")[0] in _RESERVED:
        text += "_"
    return text


MIN_TITLE = 10              # a track title is never cut shorter than this to make a path fit
STEM_LIMIT = 180            # the longest file name (without extension) ripflow writes


def _units(text: str) -> int:
    """Length as Windows counts it: UTF-16 code units (an emoji is 2, é or 漢 is 1)."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def fit_stems(pattern: str, rows: list[dict], folder: str, max_path: int, floor: int,
              suffix: int = 5) -> tuple[list[str], dict[str, int], bool]:
    """File names (no extension) for one album, short enough that folder + name + extension stays
    within max_path. Every track gets the same cut: first the album name, down to `floor`
    characters, then the artist names, down to `floor`, and only then the titles; each ends on a
    whole word where it can. A name also stays within STEM_BYTES. Folder names are not touched here. Returns (names, the cuts made {field: length}, whether everything fits)."""
    room = min(STEM_LIMIT, max_path - _units(folder) - 1 - suffix)
    caps: dict[str, int] = {}

    def names() -> list[str]:
        cut = lambda k, v: _cut(v, caps[k], MIN_TITLE if k == "title" else floor) if k in caps else v
        return [safe_component(pattern.format(**{k: cut(k, v) for k, v in r.items()}),
                               limit=10 ** 6, max_bytes=10 ** 6) for r in rows]

    def fits() -> bool:
        return all(_units(n) <= room and len(n.encode("utf-8", "surrogatepass")) <= STEM_BYTES
                   for n in names())

    for keys, low in ((("album",), floor), (("albumartist", "artist"), floor), (("title",), MIN_TITLE)):
        if fits():
            break
        for n in range(max(len(r[k]) for r in rows for k in keys) - 1, low - 1, -1):
            caps.update(dict.fromkeys(keys, n))
            if fits():
                break
    return names(), caps, fits()


def natural_key(text: str) -> list:
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


def lead_int(text: str, default: int = 0) -> int:
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else default
