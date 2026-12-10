"""Idempotenter Rekordbox-XML-Writer für automatisch erkannte Cues.

Entkoppelt von ``sc_digger/rekordbox.py`` (das die Inbox-XML jedes Mal neu erzeugt):
Dieses Modul aktualisiert ``<POSITION_MARK>``-Knoten in einer bestehenden Rekordbox-XML
gezielt und idempotent:
- Konfigurierbar als Memory Cues (``Num="-1"``), Hot Cues (``Num="0..7"`` inkl. RGB) oder beides.
- Bestehende manuelle Cues (und Loops) bleiben unverändert erhalten; belegte manuelle
  Hot-Cue-Pads werden nie überschrieben.
- Konsistentes Pfad-Matching über ``file://localhost/...`` (NFC, URL-Decoding, ``path_map``).
- Atomares Schreiben: Backup der bestehenden XML + Temp-Datei im Zielordner +
  XML-Validierung vor ``os.replace()`` + ``--dry-run``-Modus.
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote, unquote

from sc_digger.cue_analyzer import CueAnalyzerConfig, CuePoint, analyze_audio_file

log = logging.getLogger(__name__)

RGBColor = tuple[int, int, int]

VALID_CUE_MODES = ("memory", "hot", "both")

DEFAULT_SECTION_COLORS: dict[str, RGBColor] = {
    "intro": (0, 255, 0),      # Grün
    "buildup": (255, 255, 0),  # Gelb
    "drop": (255, 0, 0),       # Rot
    "outro": (0, 128, 255),    # Blau
}

DEFAULT_SECTION_PADS: dict[str, int] = {
    "intro": 0,    # Pad A
    "buildup": 1,  # Pad B
    "drop": 2,     # Pad C
    "outro": 3,    # Pad D
}

_AUDIO_EXTS = frozenset({".wav", ".aiff", ".aif", ".flac", ".mp3", ".m4a"})
_SKIP_PREFIXES = ("_rejected", ".", "_dl_", ".cloud-tmp", "_eingang")
# XML 1.0 verbietet Steuerzeichen außer TAB (\x09), LF (\x0a) und CR (\x0d).
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]")
_HEX_COLOR_RE = re.compile(r"^#([0-9A-Fa-f]{2})([0-9A-Fa-f]{2})([0-9A-Fa-f]{2})$")
_DRIVE_RE = re.compile(r"^([a-zA-Z]):(/|$)")


def _xml_safe(value: object) -> str:
    """Entfernt XML-1.0-illegale Steuerzeichen aus Attributwerten."""
    return _XML_ILLEGAL_RE.sub("", str(value or ""))


def parse_rgb_color(value: str | Sequence[int]) -> RGBColor:
    """Parst einen RGB-Farbcode aus ``#RRGGBB``, ``"R,G,B"`` oder ``(R, G, B)``."""
    if isinstance(value, str):
        text = value.strip()
        m = _HEX_COLOR_RE.fullmatch(text)
        if m:
            return (int(m.group(1), 16), int(m.group(2), 16), int(m.group(3), 16))
        parts = [p.strip() for p in text.split(",")]
        if len(parts) == 3:
            try:
                rgb = tuple(int(p) for p in parts)
            except ValueError as exc:
                raise ValueError(f"Ungültiger RGB-Farbcode: {value!r}") from exc
            if all(0 <= c <= 255 for c in rgb):
                return (rgb[0], rgb[1], rgb[2])
        raise ValueError(f"Ungültiger RGB-Farbcode: {value!r} (erwartet #RRGGBB oder R,G,B)")

    if isinstance(value, (tuple, list)) and len(value) == 3:
        vals: list[int] = []
        for c in value:
            if isinstance(c, bool) or not isinstance(c, int) or not (0 <= c <= 255):
                raise ValueError(f"Ungültige RGB-Komponente: {c!r}")
            vals.append(c)
        return (vals[0], vals[1], vals[2])

    raise ValueError(f"Ungültiger RGB-Farbtyp: {value!r}")


@dataclass(frozen=True)
class RekordboxXmlConfig:
    """Konfiguration für den idempotenten Rekordbox-XML-Writer."""

    cue_mode: str = "both"
    auto_prefix: str = "[Auto]"
    backup_existing: bool = True
    colors: dict[str, RGBColor] = field(default_factory=lambda: dict(DEFAULT_SECTION_COLORS))
    path_map: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.cue_mode not in VALID_CUE_MODES:
            raise ValueError(
                f"Ungültiger cue_mode {self.cue_mode!r} (erlaubt: {', '.join(VALID_CUE_MODES)})"
            )
        if not isinstance(self.auto_prefix, str) or not self.auto_prefix.strip():
            raise ValueError("auto_prefix darf nicht leer sein")
        # Farben prüfen & kopieren, damit Defaults nie mutiert werden
        validated: dict[str, RGBColor] = dict(DEFAULT_SECTION_COLORS)
        for kind, col in self.colors.items():
            validated[str(kind).strip().lower()] = parse_rgb_color(col)
        object.__setattr__(self, "colors", validated)
        object.__setattr__(self, "path_map", dict(self.path_map))

    @classmethod
    def from_config(cls, cfg: Any = None) -> "RekordboxXmlConfig":
        """Liest ``cues.*`` und ``rekordbox.path_map`` defensiv aus Config oder Mapping."""
        raw_root: Mapping[str, Any] = {}
        if cfg is not None:
            candidate = getattr(cfg, "raw", cfg)
            if isinstance(candidate, Mapping):
                raw_root = candidate

        cues_cfg = raw_root.get("cues")
        if not isinstance(cues_cfg, Mapping):
            cues_cfg = {}

        rb_cfg = raw_root.get("rekordbox")
        if not isinstance(rb_cfg, Mapping):
            rb_cfg = {}

        mode = cues_cfg.get("xml_mode", cls.cue_mode)
        if not isinstance(mode, str) or mode not in VALID_CUE_MODES:
            mode = cls.cue_mode

        raw_prefix = cues_cfg.get("auto_prefix", cls.auto_prefix)
        auto_prefix = raw_prefix.strip() if isinstance(raw_prefix, str) and raw_prefix.strip() else cls.auto_prefix

        raw_backup = cues_cfg.get("xml_backup", cls.backup_existing)
        backup_existing = cls.backup_existing if raw_backup is None else bool(raw_backup)

        colors = dict(DEFAULT_SECTION_COLORS)
        raw_colors = cues_cfg.get("colors")
        if isinstance(raw_colors, Mapping):
            for kind, col in raw_colors.items():
                try:
                    colors[str(kind).strip().lower()] = parse_rgb_color(col)
                except ValueError as exc:
                    log.warning("Ignoriere ungültige Cue-Farbe cues.colors.%s=%r: %s", kind, col, exc)

        raw_map = rb_cfg.get("path_map")
        path_map: dict[str, str] = {}
        if isinstance(raw_map, Mapping):
            for k, v in raw_map.items():
                if isinstance(k, str) and isinstance(v, str):
                    path_map[k] = v

        return cls(
            cue_mode=mode,
            auto_prefix=auto_prefix,
            backup_existing=backup_existing,
            colors=colors,
            path_map=path_map,
        )


@dataclass(frozen=True)
class TrackCueUpdate:
    """Cue-Update für einen einzelnen Track in der Rekordbox-XML."""

    track_path: str | Path
    cues: tuple[CuePoint, ...]
    bpm: float | None = None


@dataclass(frozen=True)
class XmlMergeReport:
    """Ergebnisbericht eines XML-Merge-Laufs (inkl. Dry-Run)."""

    xml_path: Path
    backup_path: Path | None
    dry_run: bool
    tracks_matched: int
    tracks_unmatched: tuple[str, ...]
    manual_cues_preserved: int
    auto_cues_removed: int
    auto_cues_written: int
    slot_conflicts_avoided: int


def _apply_path_map(path_str: str, path_map: Mapping[str, str]) -> str:
    """Wendet path_map (Server-Pfad -> Laptop-Pfad) an Pfadgrenzen an; längstes Präfix gewinnt."""
    if not path_map:
        return path_str
    s = path_str.replace("\\", "/")
    best_key: str | None = None
    best_len = -1
    for prefix in path_map:
        p = str(prefix).replace("\\", "/")
        if p == "/":
            matches = s.startswith("/")
            match_len = 1
        else:
            p_clean = p.rstrip("/")
            matches = s == p_clean or s.startswith(p_clean + "/")
            match_len = len(p_clean)
        if matches and match_len > best_len:
            best_len = match_len
            best_key = prefix
    if best_key is None:
        return s
    target = str(path_map[best_key]).replace("\\", "/").rstrip("/")
    p = str(best_key).replace("\\", "/")
    rel = s if p == "/" else s[len(p.rstrip("/")) :]
    return target + rel


def normalize_location_key(
    path_or_url: str | Path,
    path_map: Mapping[str, str] | None = None,
) -> str:
    """Normalisiert Dateipfad oder ``file://localhost/...``-URL zu einem konsistenten Vergleichsschlüssel.

    Entfernt ``file://localhost/`` bzw. ``file:///``, dekodiert Prozent-Escapes, vereinheitlicht
    Pfadtrenner auf ``/``, normalisiert Unicode nach NFC (wichtig für macOS/SoundCloud NFD-Umlaute),
    wendet optional ``path_map`` an und normalisiert Windows-Laufwerksbuchstaben (``z:/`` → ``Z:/``).
    """
    raw = str(path_or_url).strip()
    lower = raw.lower()
    if lower.startswith("file://localhost/"):
        raw = raw[len("file://localhost/") :]
        raw = unquote(raw)
    elif lower.startswith("file:///"):
        raw = raw[len("file:///") :]
        raw = unquote(raw)
        # Unter POSIX liefert file:///music/a.flac nach Entfernen von file:/// -> music/a.flac;
        # ist kein Windows-Laufwerk vorhanden, führenden Slash erhalten.
        if not _DRIVE_RE.match(raw):
            raw = "/" + raw

    s = unicodedata.normalize("NFC", raw.replace("\\", "/"))
    if path_map:
        s = unicodedata.normalize("NFC", _apply_path_map(s, path_map))

    # Doppelte Slashes im Inneren zusammenfassen, führenden Slash bei POSIX erhalten
    leading = "/" if s.startswith("/") else ""
    parts = [p for p in s.split("/") if p]
    normalized = leading + "/".join(parts)

    # Windows-Laufwerksbuchstabe (z. B. /Z:/... oder z:/...) kanonisch als Z:/...
    if normalized.startswith("/") and len(normalized) >= 3 and normalized[2] == ":" and normalized[1].isalpha():
        normalized = normalized[1:]
    m = _DRIVE_RE.match(normalized)
    if m:
        normalized = m.group(1).upper() + ":" + normalized[2:]
    return normalized


def to_rekordbox_location(
    path_or_url: str | Path,
    path_map: Mapping[str, str] | None = None,
) -> str:
    """Kodiert einen Pfad kanonisch als Rekordbox-Location ``file://localhost/...`` (NFC)."""
    key = normalize_location_key(path_or_url, path_map=path_map)
    return "file://localhost/" + quote(key, safe="/:")


def format_auto_cue_name(label: str, *, auto_prefix: str = "[Auto]") -> str:
    """Erzeugt den XML-Namen eines automatisch verwalteten Cues (z. B. ``[Auto] Drop``)."""
    prefix = auto_prefix.strip()
    clean_label = str(label).strip()
    if not clean_label:
        return _xml_safe(prefix)
    return _xml_safe(f"{prefix} {clean_label}")


def is_auto_position_mark(elem: ET.Element, *, auto_prefix: str = "[Auto]") -> bool:
    """True, wenn ``elem`` ein von diesem Writer automatisch erzeugter Cue-Punkt ist.

    Loops (``Type="4"``) und manuelle Cues ohne das konfigurierte Präfix geben False zurück
    und bleiben beim Merge garantiert unangetastet.
    """
    if elem.tag != "POSITION_MARK":
        return False
    if (elem.get("Type") or "0").strip() != "0":
        return False
    prefix = auto_prefix.strip()
    if not prefix:
        return False
    name = (elem.get("Name") or "").strip()
    return name == prefix or name.startswith(prefix + " ")


def _position_mark_sort_key(elem: ET.Element) -> tuple[float, int, int, str]:
    """Deterministische Sortierung: chronologisch nach Start, Hot Cues vor Memory Cues."""
    try:
        start = float(elem.get("Start") or "0")
        if not math.isfinite(start):
            start = 0.0
    except ValueError:
        start = 0.0
    try:
        num = int(elem.get("Num") or "-1")
    except ValueError:
        num = -1
    is_memory = 1 if num < 0 else 0
    return (start, is_memory, num, elem.get("Name") or "")


def merge_track_cues(
    track_elem: ET.Element,
    cues: Sequence[CuePoint],
    config: RekordboxXmlConfig,
) -> tuple[int, int, int, int]:
    """Aktualisiert die Auto-Cues eines ``<TRACK>``-Knotens idempotent in-place.

    - Manuelle ``<POSITION_MARK>``-Knoten bleiben vollständig unverändert.
    - Bisherige Auto-Cues (mit ``config.auto_prefix``) werden entfernt und sauber neu gesetzt.
    - Manuell belegte Hot-Cue-Slots (``0..7``) werden nie überschrieben; bei Konflikt wird der
      nächste freie Slot genutzt (oder auf Memory Cue zurückgefallen, falls alle 8 Pads belegt).

    Rückgabe: ``(manual_preserved, auto_removed, auto_written, slot_conflicts_avoided)``.
    """
    other_children: list[ET.Element] = []
    manual_marks: list[ET.Element] = []
    auto_removed = 0

    for child in list(track_elem):
        if child.tag != "POSITION_MARK":
            other_children.append(child)
        elif is_auto_position_mark(child, auto_prefix=config.auto_prefix):
            auto_removed += 1
        else:
            manual_marks.append(child)

    # Manuell belegte Hot-Cue-Slots (0..7) schützen
    occupied_slots: set[int] = set()
    for mark in manual_marks:
        try:
            num = int(mark.get("Num") or "-1")
        except ValueError:
            continue
        if 0 <= num <= 7:
            occupied_slots.add(num)

    want_hot = config.cue_mode in ("hot", "both")
    want_memory = config.cue_mode in ("memory", "both")

    valid_cues = [c for c in cues if math.isfinite(c.start_s) and c.start_s >= 0.0]

    # 2-Pass-Slot-Zuweisung: Zuerst erhalten alle Auto-Cues ihr Standard-Pad (falls nicht
    # manuell belegt), danach weichen nur tatsächlich kollidierende Cues auf freie Pads aus.
    # So stiehlt ein ausgewichenes Intro nicht das Standard-Pad von Build-up oder Outro.
    assigned_slots: dict[int, int | None] = {}
    slot_conflicts_avoided = 0
    if want_hot:
        deferred: list[int] = []
        for idx, cue in enumerate(valid_cues):
            preferred = DEFAULT_SECTION_PADS.get(cue.kind.lower())
            if preferred is not None and preferred not in occupied_slots:
                occupied_slots.add(preferred)
                assigned_slots[idx] = preferred
            else:
                deferred.append(idx)

        for idx in deferred:
            slot_conflicts_avoided += 1
            chosen = next((cand for cand in range(8) if cand not in occupied_slots), None)
            if chosen is not None:
                occupied_slots.add(chosen)
            assigned_slots[idx] = chosen

    new_marks: list[ET.Element] = []

    for idx, cue in enumerate(valid_cues):
        name = format_auto_cue_name(cue.label, auto_prefix=config.auto_prefix)
        start_str = f"{cue.start_s:.3f}"
        color = config.colors.get(cue.kind.lower(), DEFAULT_SECTION_COLORS.get(cue.kind.lower()))
        memory_emitted = False

        if want_hot:
            chosen_slot = assigned_slots.get(idx)
            if chosen_slot is not None:
                attrs = {
                    "Name": name,
                    "Type": "0",
                    "Start": start_str,
                    "Num": str(chosen_slot),
                }
                if color is not None:
                    attrs["Red"], attrs["Green"], attrs["Blue"] = (
                        str(color[0]),
                        str(color[1]),
                        str(color[2]),
                    )
                new_marks.append(ET.Element("POSITION_MARK", attrs))
            else:
                log.warning(
                    "Alle 8 Hot-Cue-Pads manuell belegt – weiche für %r (%.3f s) auf Memory Cue aus",
                    name,
                    cue.start_s,
                )
                new_marks.append(
                    ET.Element(
                        "POSITION_MARK",
                        {"Name": name, "Type": "0", "Start": start_str, "Num": "-1"},
                    )
                )
                memory_emitted = True

        if want_memory and not memory_emitted:
            new_marks.append(
                ET.Element(
                    "POSITION_MARK",
                    {"Name": name, "Type": "0", "Start": start_str, "Num": "-1"},
                )
            )

    all_marks = sorted(manual_marks + new_marks, key=_position_mark_sort_key)

    # Kinder neu aufbauen: zuerst Nicht-Marken (z. B. <TEMPO>), dann sortierte <POSITION_MARK>
    for child in list(track_elem):
        track_elem.remove(child)
    for child in other_children:
        track_elem.append(child)
    for mark in all_marks:
        track_elem.append(mark)

    return len(manual_marks), auto_removed, len(new_marks), slot_conflicts_avoided


def validate_rekordbox_xml(xml_text: str) -> None:
    """Validiert Struktur und Cue-Attribute einer serialisierten Rekordbox-XML.

    Wirft ``ValueError`` bei ungültiger XML-Syntax, fehlendem ``DJ_PLAYLISTS``/``COLLECTION``
    oder fehlerhaften ``POSITION_MARK``-Attributen.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Ungültige Rekordbox-XML: {exc}") from exc

    if root.tag != "DJ_PLAYLISTS":
        raise ValueError(f"Erwartet Root-Element DJ_PLAYLISTS, erhalten: {root.tag!r}")

    collection = root.find("COLLECTION")
    if collection is None:
        raise ValueError("Rekordbox-XML enthält keinen COLLECTION-Abschnitt")

    tracks = collection.findall("TRACK")
    entries_attr = collection.get("Entries")
    if entries_attr is not None:
        try:
            declared = int(entries_attr)
        except ValueError as exc:
            raise ValueError(f"Ungültiges COLLECTION Entries-Attribut: {entries_attr!r}") from exc
        if declared != len(tracks):
            raise ValueError(
                f"COLLECTION Entries={declared} weicht von tatsächlicher Track-Anzahl {len(tracks)} ab"
            )

    for track in tracks:
        for mark in track.findall("POSITION_MARK"):
            raw_type = mark.get("Type")
            raw_start = mark.get("Start")
            raw_num = mark.get("Num")
            if raw_type is None or raw_start is None or raw_num is None:
                raise ValueError("POSITION_MARK fehlen Pflichtattribute (Type, Start, Num)")
            try:
                start_val = float(raw_start)
                num_val = int(raw_num)
                int(raw_type)
            except ValueError as exc:
                raise ValueError(
                    f"Ungültige POSITION_MARK-Werte: Type={raw_type!r}, Start={raw_start!r}, Num={raw_num!r}"
                ) from exc
            if not math.isfinite(start_val) or start_val < 0.0:
                raise ValueError(f"Ungültige Start-Zeit in POSITION_MARK: {raw_start!r}")
            if not (-1 <= num_val <= 7):
                raise ValueError(f"Ungültige Num-Angabe in POSITION_MARK: {raw_num!r}")
            for channel in ("Red", "Green", "Blue"):
                raw_ch = mark.get(channel)
                if raw_ch is not None:
                    try:
                        ch_val = int(raw_ch)
                    except ValueError as exc:
                        raise ValueError(f"Ungültiger Farbwert {channel}={raw_ch!r}") from exc
                    if not (0 <= ch_val <= 255):
                        raise ValueError(f"Farbwert {channel}={ch_val} außerhalb 0..255")


def _serialize_tree(root: ET.Element) -> str:
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _check_not_in_collection(xml_path: Path, collection_dir: Path | None) -> None:
    """Goldene Regel 4: Niemals in die schreibgeschützte Sammlung (/music/Schranz) schreiben."""
    if collection_dir is None:
        return
    coll_resolved = Path(collection_dir).resolve()
    target_resolved = xml_path.resolve()
    if target_resolved == coll_resolved or target_resolved.is_relative_to(coll_resolved):
        raise ValueError(
            f"XML-Pfad {xml_path} liegt in der geschützten Sammlung {coll_resolved} (Goldene Regel 4)"
        )


def _atomic_backup(xml_path: Path) -> Path:
    """Erstellt eine atomare Sicherungskopie ``<xml_path>.bak`` der bestehenden XML."""
    backup_path = xml_path.with_name(xml_path.name + ".bak")
    fd, tmp_bak = tempfile.mkstemp(dir=xml_path.parent, prefix=".", suffix=".bak.tmp")
    os.close(fd)
    tmp_bak_path = Path(tmp_bak)
    try:
        shutil.copy2(xml_path, tmp_bak_path)
        os.replace(tmp_bak_path, backup_path)
    except Exception:
        tmp_bak_path.unlink(missing_ok=True)
        raise
    return backup_path


def update_rekordbox_xml(
    xml_path: Path | str,
    updates: Sequence[TrackCueUpdate],
    *,
    config: RekordboxXmlConfig | None = None,
    dry_run: bool = False,
    collection_dir: Path | str | None = None,
) -> XmlMergeReport:
    """Aktualisiert eine bestehende Rekordbox-XML idempotent mit automatischen Cues.

    Ablauf:
    1. Schutzprüfung gegen ``collection_dir`` (Goldene Regel 4).
    2. XML einlesen und ``<TRACK>``-Knoten über normalisierte Location-Schlüssel indizieren.
    3. Idempotenter Cue-Merge je gematchtem Track (manuelle Cues bleiben erhalten).
    4. Serialisieren & im Speicher validieren.
    5. Bei ``dry_run=False``: Temp-Datei im Zielordner schreiben + ``fsync`` + von Platte
       re-validieren + Backup der Altdatei (falls ``backup_existing=True``) + ``os.replace()``.
    """
    cfg = config or RekordboxXmlConfig()
    target = Path(xml_path)
    _check_not_in_collection(target, Path(collection_dir) if collection_dir else None)

    if not target.is_file():
        raise FileNotFoundError(f"Rekordbox-XML nicht gefunden: {target}")

    original_text = target.read_text(encoding="utf-8-sig")
    try:
        root = ET.fromstring(original_text)
    except ET.ParseError as exc:
        raise ValueError(f"Bestehende Rekordbox-XML konnte nicht geparst werden ({target}): {exc}") from exc

    collection = root.find("COLLECTION")
    if collection is None:
        raise ValueError(f"Rekordbox-XML enthält keinen COLLECTION-Abschnitt: {target}")

    # Index über normalisierte Location-Schlüssel (konsistentes file://localhost/...-Matching)
    tracks_by_key: dict[str, list[ET.Element]] = {}
    for track_elem in collection.findall("TRACK"):
        loc = track_elem.get("Location") or ""
        if not loc:
            continue
        key = normalize_location_key(loc)
        tracks_by_key.setdefault(key, []).append(track_elem)

    tracks_matched = 0
    tracks_unmatched: list[str] = []
    manual_preserved_total = 0
    auto_removed_total = 0
    auto_written_total = 0
    slot_conflicts_total = 0

    for upd in updates:
        key = normalize_location_key(upd.track_path, path_map=cfg.path_map)
        matched_elems = tracks_by_key.get(key)
        # Sekundärer Check ohne path_map, falls die XML selbst Server-Pfade trägt
        if not matched_elems and cfg.path_map:
            raw_key = normalize_location_key(upd.track_path)
            matched_elems = tracks_by_key.get(raw_key)

        if not matched_elems:
            tracks_unmatched.append(str(upd.track_path))
            continue

        tracks_matched += 1
        for elem in matched_elems:
            preserved, removed, written, conflicts = merge_track_cues(elem, upd.cues, cfg)
            manual_preserved_total += preserved
            auto_removed_total += removed
            auto_written_total += written
            slot_conflicts_total += conflicts

    xml_text = _serialize_tree(root)
    validate_rekordbox_xml(xml_text)

    if dry_run:
        return XmlMergeReport(
            xml_path=target,
            backup_path=None,
            dry_run=True,
            tracks_matched=tracks_matched,
            tracks_unmatched=tuple(tracks_unmatched),
            manual_cues_preserved=manual_preserved_total,
            auto_cues_removed=auto_removed_total,
            auto_cues_written=auto_written_total,
            slot_conflicts_avoided=slot_conflicts_total,
        )

    target_dir = target.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".", suffix=".xml.tmp")
    tmp_path = Path(tmp_name)
    backup_path: Path | None = None

    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(xml_text)
            handle.flush()
            os.fsync(handle.fileno())

        # Validierung der tatsächlich geschriebenen Temp-Datei vor os.replace()
        validate_rekordbox_xml(tmp_path.read_text(encoding="utf-8"))

        if cfg.backup_existing and target.exists():
            backup_path = _atomic_backup(target)

        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    log.info(
        "Rekordbox-XML aktualisiert: %s (%d Tracks gematcht, %d Auto-Cues geschrieben, %d manuelle erhalten)",
        target,
        tracks_matched,
        auto_written_total,
        manual_preserved_total,
    )
    return XmlMergeReport(
        xml_path=target,
        backup_path=backup_path,
        dry_run=False,
        tracks_matched=tracks_matched,
        tracks_unmatched=tuple(tracks_unmatched),
        manual_cues_preserved=manual_preserved_total,
        auto_cues_removed=auto_removed_total,
        auto_cues_written=auto_written_total,
        slot_conflicts_avoided=slot_conflicts_total,
    )


def discover_audio_files(paths: Sequence[Path | str]) -> list[Path]:
    """Sammelt Audiodateien aus Einzelpfaden oder Ordnern (sortiert, ohne _rejected/Temp)."""
    found: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file():
            if p.suffix.lower() in _AUDIO_EXTS:
                found.append(p)
        elif p.is_dir():
            for root, dirs, files in os.walk(p):
                root_path = Path(root)
                rel_parts = root_path.relative_to(p).parts
                if any(any(part.startswith(pfx) for pfx in _SKIP_PREFIXES) for part in rel_parts):
                    continue
                dirs[:] = sorted(
                    d for d in dirs if not any(d.startswith(pfx) for pfx in _SKIP_PREFIXES)
                )
                for fname in sorted(files):
                    if any(fname.startswith(pfx) for pfx in _SKIP_PREFIXES):
                        continue
                    fpath = root_path / fname
                    if fpath.suffix.lower() in _AUDIO_EXTS:
                        found.append(fpath)
    return found


def analyze_and_update_xml(
    xml_path: Path | str,
    audio_paths: Sequence[Path | str],
    *,
    analyzer_config: CueAnalyzerConfig | None = None,
    xml_config: RekordboxXmlConfig | None = None,
    dry_run: bool = False,
    collection_dir: Path | str | None = None,
) -> XmlMergeReport:
    """Analysiert Audiodateien per ``cue_analyzer`` und schreibt die Cues idempotent in die XML."""
    files = discover_audio_files(audio_paths)
    updates: list[TrackCueUpdate] = []
    for audio_file in files:
        res = analyze_audio_file(audio_file, config=analyzer_config)
        if res.cues:
            updates.append(TrackCueUpdate(track_path=audio_file, cues=res.cues, bpm=res.bpm))
    return update_rekordbox_xml(
        xml_path,
        updates,
        config=xml_config,
        dry_run=dry_run,
        collection_dir=collection_dir,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI: ``python -m sc_digger.rekordbox_xml --xml <pfad> <audio_oder_ordner...>``."""
    parser = argparse.ArgumentParser(
        prog="python -m sc_digger.rekordbox_xml",
        description="Idempotenter Rekordbox-XML-Writer für automatische Cue-Punkte.",
    )
    parser.add_argument("--xml", required=True, help="Pfad zur bestehenden Rekordbox-XML")
    parser.add_argument("paths", nargs="+", help="Audiodateien oder Ordner zum Analysieren")
    parser.add_argument("--config", default=None, help="Optionale config.yaml für Defaults")
    parser.add_argument(
        "--mode",
        choices=VALID_CUE_MODES,
        default=None,
        help="Cue-Modus: memory, hot oder both",
    )
    parser.add_argument(
        "--quantize-bars",
        type=int,
        choices=(4, 8),
        default=None,
        help="Quantisierungsraster in Takten (4 oder 8)",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=None,
        help="Mindest-Konfidenz für Build-up/Drop (0.0–1.0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Nur prüfen und Merge-Bericht ausgeben, keine XML oder Backup schreiben",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Kein .bak-Backup vor dem Überschreiben anlegen",
    )
    args = parser.parse_args(argv)

    cfg_obj = None
    collection_dir: Path | None = None
    if args.config:
        from sc_digger.models import Config

        cfg_obj = Config.load(args.config)
        coll_str = (cfg_obj.raw.get("download") or {}).get("collection_dir")
        if coll_str:
            collection_dir = Path(coll_str)

    base_an = CueAnalyzerConfig.from_config(cfg_obj)
    an_cfg = CueAnalyzerConfig(
        bpm_min=base_an.bpm_min,
        bpm_max=base_an.bpm_max,
        quantize_bars=args.quantize_bars if args.quantize_bars is not None else base_an.quantize_bars,
        min_confidence=args.min_confidence if args.min_confidence is not None else base_an.min_confidence,
    )

    base_xml = RekordboxXmlConfig.from_config(cfg_obj)
    xml_cfg = RekordboxXmlConfig(
        cue_mode=args.mode if args.mode is not None else base_xml.cue_mode,
        auto_prefix=base_xml.auto_prefix,
        backup_existing=False if args.no_backup else base_xml.backup_existing,
        colors=base_xml.colors,
        path_map=base_xml.path_map,
    )

    try:
        report = analyze_and_update_xml(
            Path(args.xml),
            args.paths,
            analyzer_config=an_cfg,
            xml_config=xml_cfg,
            dry_run=args.dry_run,
            collection_dir=collection_dir,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"FEHLER: {exc}", file=sys.stderr)
        return 1

    prefix = "[DRY-RUN] " if report.dry_run else ""
    print(
        f"{prefix}Rekordbox-XML {report.xml_path}: "
        f"{report.tracks_matched} Tracks gematcht, {len(report.tracks_unmatched)} nicht gefunden | "
        f"Auto-Cues geschrieben: {report.auto_cues_written} (ersetzt: {report.auto_cues_removed}), "
        f"manuelle erhalten: {report.manual_cues_preserved}"
    )
    if report.backup_path is not None:
        print(f"Backup: {report.backup_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
