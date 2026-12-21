"""Metadaten-Normalisierung, Dateinamen-Sanitizing und Cover-Art-Aufbereitung.

Reine Logik ohne Pipeline-Seiteneffekte: bereinigt SoundCloud-Artist/Title-Strings
(Promo-Rauschen, doppelte Artists, Remix-Klammern, NFC), erzeugt FAT32-/CDJ-sichere
Dateinamen ohne ``[<sc_id>]``-Präfix und bereitet Cover-Art als Baseline-JPEG auf.
"""
from __future__ import annotations

import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

# SoundCloud-Promo-Rauschen in eckigen/runden Klammern oder Sternchen
_PROMO_WORDS = (
    r"free\s*d(?:ownload|l)",
    r"(?:sc\s+)?premiere",
    r"out\s+now(?:\s+on\s+[^)\]]+)?",
    r"exclu(?:sive)?",
    r"available\s+now(?:\s+on\s+[^)\]]+)?",
    r"promo(?:\s+clip)?",
    r"clip",
    r"preview",
    r"snippet",
    r"teaser",
    r"buy(?:\s+link)?",
    r"free",
)
_PROMO_INNER = "(?:" + "|".join(_PROMO_WORDS) + ")"
_PROMO_BRACKET_RE = re.compile(
    rf"(?:\[\s*{_PROMO_INNER}\s*\]|\(\s*{_PROMO_INNER}\s*\)|\*\s*{_PROMO_INNER}\s*\*)",
    re.IGNORECASE,
)
_PROMO_TRAILING_RE = re.compile(
    rf"(?:\s+[-–—|•]?\s*{_PROMO_INNER})+\s*$",
    re.IGNORECASE,
)
_PROMO_LEADING_RE = re.compile(
    rf"^(?:{_PROMO_INNER}\s*[-–—:|•]\s*)+",
    re.IGNORECASE,
)

# Echte Mix-/Version-Keywords (dürfen NICHT als Promo entfernt werden)
_MIX_KEYWORDS = (
    r"remix|rmx|edit|rework|bootleg|mashup|vip|dub|mix|version|cut|flip|refix|"
    r"instrumental|acapella|extended|original|club|radio"
)
_MIX_BRACKET_RE = re.compile(
    rf"[\(\[]\s*([^\)\]]*?\b(?:{_MIX_KEYWORDS})\b[^\)\]]*?)\s*[\)\]]",
    re.IGNORECASE,
)
_PURE_MIX_RE = re.compile(
    rf"^(?:.+?\s+)?(?:{_MIX_KEYWORDS})(?:\s+(?:mix|edit|version))?$",
    re.IGNORECASE,
)

_STANDARD_MIX_CASING: dict[str, str] = {
    "original mix": "Original Mix",
    "extended mix": "Extended Mix",
    "radio edit": "Radio Edit",
    "club mix": "Club Mix",
    "vip": "VIP",
    "vip mix": "VIP Mix",
    "instrumental": "Instrumental",
    "acapella": "Acapella",
}

_MIX_WORD_CASING: dict[str, str] = {
    "remix": "Remix",
    "rmx": "Remix",
    "edit": "Edit",
    "rework": "Rework",
    "bootleg": "Bootleg",
    "mashup": "Mashup",
    "vip": "VIP",
    "dub": "Dub",
    "mix": "Mix",
    "version": "Version",
    "cut": "Cut",
    "flip": "Flip",
    "refix": "Refix",
    "extended": "Extended",
    "original": "Original",
    "club": "Club",
    "radio": "Radio",
    "instrumental": "Instrumental",
    "acapella": "Acapella",
}

_SPLIT_DASH_RE = re.compile(r"\s+[-–—]\s+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_ILLEGAL_FN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')

# Unicode-Codepoints, die zu Emojis/Symbol-Deko gehören (für CDJ/FAT32 entfernen)
_EMOJI_EXTRA_CHARS = frozenset({"\ufe0e", "\ufe0f", "\u200d", "\u20e3"})


@dataclass(frozen=True)
class CleanTrackMeta:
    """Bereinigte Track-Metadaten samt CDJ-/FAT32-sicherem Dateinamen-Stamm."""

    artist: str
    title: str
    mix_version: str | None
    filename_stem: str


def _is_emoji_char(ch: str) -> bool:
    if ch in _EMOJI_EXTRA_CHARS:
        return True
    cp = ord(ch)
    if 0x1F3FB <= cp <= 0x1F3FF or 0x1F1E6 <= cp <= 0x1F1FF:
        return True
    return unicodedata.category(ch) == "So"


def _strip_emojis(text: str) -> str:
    return "".join(ch for ch in text if not _is_emoji_char(ch))


def _collapse_ws(text: str) -> str:
    return _MULTI_SPACE_RE.sub(" ", unicodedata.normalize("NFC", text)).strip()


def _normalize_mix_label(raw: str) -> str:
    cleaned = _collapse_ws(raw)
    low = cleaned.lower()
    if low in _STANDARD_MIX_CASING:
        return _STANDARD_MIX_CASING[low]
    words = cleaned.split(" ")
    out: list[str] = []
    for w in words:
        repl = _MIX_WORD_CASING.get(w.lower())
        out.append(repl if repl is not None else w)
    return " ".join(out)


def _strip_promo_noise(text: str) -> str:
    s = _PROMO_BRACKET_RE.sub(" ", text)
    s = _PROMO_LEADING_RE.sub("", s)
    s = _PROMO_TRAILING_RE.sub("", s)
    s = _strip_emojis(s)
    # Übrig gebliebene leere Klammern oder Rand-Trenner entfernen
    s = re.sub(r"\(\s*\)|\[\s*\]", " ", s)
    s = _collapse_ws(s)
    s = s.strip(" -–—|•*")
    return _collapse_ws(s)


def sanitize_filename_stem(raw: str, *, max_bytes: int = 180, strip_emojis: bool = True) -> str:
    """Normalisiert einen Dateinamen-Stamm auf NFC, entfernt FAT32/CDJ-Problemzeichen
    und kürzt UTF-8-byte-sicher auf höchstens ``max_bytes`` Bytes.
    """
    s = unicodedata.normalize("NFC", str(raw or ""))
    if strip_emojis:
        s = _strip_emojis(s)
    s = _ILLEGAL_FN_CHARS_RE.sub(" ", s)
    s = _collapse_ws(s).strip(" .")
    if max_bytes > 0:
        encoded = s.encode("utf-8")
        if len(encoded) > max_bytes:
            s = encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip(" .")
    return s or "track"


def clean_metadata(artist: str, title: str, *, max_stem_bytes: int = 180) -> CleanTrackMeta:
    """Bereinigt Artist und Titel (Promo-Rauschen, doppelter Artist, Mix-Klammern, NFC)
    und erzeugt ``filename_stem`` ohne ``[<sc_id>]``-Präfix.
    """
    clean_artist = _collapse_ws(_strip_emojis(_PROMO_BRACKET_RE.sub(" ", str(artist or ""))))
    clean_title = _strip_promo_noise(str(title or ""))

    # "Artist - Title" / Label-Uploader auflösen, wenn ein klarer Gedankenstrich-Trenner vorliegt
    parts = _SPLIT_DASH_RE.split(clean_title, maxsplit=1)
    if len(parts) == 2:
        left, right = parts[0].strip(), parts[1].strip()
        if left and right:
            if clean_artist and left.casefold() == clean_artist.casefold():
                clean_title = right
            elif _PURE_MIX_RE.match(right) and "(" not in right and "[" not in right:
                # z.B. "Track Name - XY Remix" -> Mix-Zusatz in Klammern, Artist behalten
                clean_title = f"{left} ({right})"
            else:
                clean_artist = left
                clean_title = right

    # Mix-/Remix-Zusätze in runden Klammern vereinheitlichen und letzten Mix-Zusatz merken
    mix_version: str | None = None

    def _replace_mix(m: re.Match[str]) -> str:
        nonlocal mix_version
        norm = _normalize_mix_label(m.group(1))
        mix_version = norm
        return f"({norm})"

    clean_title = _MIX_BRACKET_RE.sub(_replace_mix, clean_title)
    clean_title = _collapse_ws(clean_title)

    stem_raw = f"{clean_artist} - {clean_title}" if clean_artist else clean_title
    filename_stem = sanitize_filename_stem(stem_raw, max_bytes=max_stem_bytes)
    return CleanTrackMeta(
        artist=clean_artist,
        title=clean_title,
        mix_version=mix_version,
        filename_stem=filename_stem,
    )


def prepare_artwork(
    raw_bytes: bytes, *, max_px: int = 800, max_kb: int = 500
) -> tuple[bytes, str] | None:
    """Bereitet Cover-Art als RGB-Baseline-JPEG (``progressive=False``) auf.

    Skaliert proportional auf höchstens ``max_px x max_px`` und reduziert die
    JPEG-Qualität schrittweise bis ``<= max_kb * 1024`` Bytes. Ungültige Bytes -> ``None``.
    Wirft nie.
    """
    if not raw_bytes or not isinstance(raw_bytes, (bytes, bytearray)):
        return None
    max_bytes = max(1, int(max_kb)) * 1024
    raw = bytes(raw_bytes)

    try:
        from PIL import Image, ImageOps
    except ImportError:
        if len(raw) <= max_bytes:
            if raw.startswith(b"\xff\xd8\xff"):
                return (raw, "image/jpeg")
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                return (raw, "image/png")
        return None

    try:
        with Image.open(io.BytesIO(raw)) as opened:
            img = ImageOps.exif_transpose(opened)
            if img.mode != "RGB":
                img = img.convert("RGB")
            px = max(1, int(max_px))
            if max(img.size) > px:
                img.thumbnail((px, px), Image.Resampling.LANCZOS)

            for _ in range(4):
                for quality in (90, 85, 80, 75, 70, 60, 50, 40, 30):
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=False)
                    data = buf.getvalue()
                    if len(data) <= max_bytes:
                        return (data, "image/jpeg")
                new_w = max(16, int(img.width * 0.75))
                new_h = max(16, int(img.height * 0.75))
                if (new_w, new_h) == img.size:
                    break
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        return None
    except Exception as e:
        log.debug("Cover-Art konnte nicht aufbereitet werden: %s", e)
        return None


def download_artwork(
    url: str | None, *, timeout: float = 10.0, max_download_bytes: int = 10 * 1024 * 1024
) -> bytes | None:
    """Lädt Cover-Art per HTTPS (optional SoundCloud ``-t500x500.`` Upgrade). Wirft nie."""
    if not url or not isinstance(url, str):
        return None
    clean_url = url.strip()
    parsed = urlsplit(clean_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or not host:
        return None

    candidates = [clean_url]
    if (host == "sndcdn.com" or host.endswith(".sndcdn.com")) and "-large." in parsed.path:
        candidates.insert(0, clean_url.replace("-large.", "-t500x500."))

    for candidate in candidates:
        try:
            with requests.get(candidate, timeout=timeout, stream=True) as resp:
                if resp.status_code != 200:
                    continue
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_download_bytes:
                        chunks.clear()
                        break
                    chunks.append(chunk)
                if chunks:
                    return b"".join(chunks)
        except Exception as e:
            log.debug("Cover-Download fehlgeschlagen (%s): %s", candidate, e)
    return None


def load_fallback_artwork() -> tuple[bytes, str] | None:
    """Lädt das eingebaute sc-digger-Logo als Fallback-Cover (JPEG). Wirft nie."""
    from pathlib import Path

    path = Path(__file__).resolve().parent / "web" / "static" / "img" / "cover-fallback.jpg"
    try:
        if path.is_file():
            return (path.read_bytes(), "image/jpeg")
    except Exception as e:
        log.debug("Fallback-Cover konnte nicht geladen werden: %s", e)
    return None
