"""Rekordbox-XML-Export: Playlists pro Woche aus der Inbox für Rekordbox generieren."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from sc_digger import cues, organize, phrase
from sc_digger.db import TrackDB
from sc_digger.models import Config
from sc_digger.style import (
    StyleCluster,
    Subgenre,
    VersionType,
    classify_track,
    format_compact_rekordbox_comment,
    format_rekordbox_comment,
    recommend_rekordbox_color,
)

log = logging.getLogger(__name__)

STYLE_CLUSTER_PLAYLISTS: list[tuple[StyleCluster, str]] = [
    (StyleCluster.FUNDAMENT, "Fundament & Tools"),
    (StyleCluster.NOISE, "Noise & Extremhärte"),
    (StyleCluster.EMOTION, "Emotion & Dramaturgie"),
    (StyleCluster.CROSSOVER, "Rhythmus-Crossover"),
]

SUBGENRE_PLAYLISTS: list[tuple[Subgenre, str]] = [
    (Subgenre.TRIBAL, "Tribal"),
    (Subgenre.HARDGROOVE, "Hardgroove"),
    (Subgenre.CLASSIC, "Classic"),
    (Subgenre.INDUSTRIAL, "Industrial"),
    (Subgenre.ACID, "Acid"),
    (Subgenre.TERROR, "Terror"),
    (Subgenre.NEO, "Neo"),
    (Subgenre.MELODIC, "Melodic"),
    (Subgenre.BOUNCE, "Bounce"),
    (Subgenre.PSY, "Psy"),
    (Subgenre.REVERSE_BASS, "Reverse Bass"),
    (Subgenre.EBM, "EBM"),
    (Subgenre.CROSSBREED, "Crossbreed"),
]

VERSION_TYPE_PLAYLISTS: list[tuple[VersionType, str]] = [
    (VersionType.TOOL, "Tools"),
    (VersionType.EDIT, "Edits"),
    (VersionType.BOOTLEG, "Bootlegs"),
    (VersionType.REMIX, "Remixe"),
    (VersionType.VIP, "VIPs"),
    (VersionType.MASHUP, "Mashups"),
    (VersionType.FLIP, "Flips"),
    (VersionType.REWORK, "Reworks"),
    (VersionType.ORIGINAL, "Originale"),
]

KINDS = {
    ".wav": "WAV File",
    ".aiff": "AIFF File",
    ".aif": "AIFF File",
    ".flac": "FLAC File",
    ".mp3": "MP3 File",
    ".m4a": "M4A File",
}

_SKIP_PREFIXES = ("_rejected", ".", "_dl_", ".cloud-tmp", "_eingang")


@dataclass
class InboxTrack:
    path: Path
    title: str
    artist: str
    genre: str
    bpm: float | None
    key: str
    comment: str
    duration_s: float
    size: int
    added: datetime  # added = mtime (lokale Zeit)
    first_kick_s: float | None = None
    drop_s: float | None = None
    breakdown_s: float | None = None
    breakdown_kind: str | None = None
    drop2_s: float | None = None
    outro_s: float | None = None
    percussion_loop_s: float | None = None
    snare_fill_s: float | None = None
    lufs: float | None = None
    sc_id: str | None = None


_SCID_RE = re.compile(r"^\[(\d+)\]")
_SCID_SUFFIX_RE = re.compile(r"_\d+$")
# XML 1.0 verbietet Steuerzeichen außer TAB (\x09), LF (\x0a) und CR (\x0d).
# ET.tostring schreibt sie trotzdem roh/als Entity, woraufhin Rekordbox und ET.fromstring abbrechen.
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]")


def _xml_safe(value: object) -> str:
    """Entfernt XML-1.0-illegale Steuerzeichen aus einem Attributwert."""
    return _XML_ILLEGAL_RE.sub("", str(value or ""))


def _finite_nonneg(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


def _finite_pos(value: float | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def soundcloud_id_from_name(name: str) -> str | None:
    """ID aus einem Dateinamen, der mit "[<Ziffern>]" beginnt, sonst None. Eine "_<n>"-Endung
    vor der Dateiendung ändert nichts."""
    m = _SCID_RE.match(name)
    if m is None:
        return None
    return m.group(1)


def _dedupe_sort_key(t: InboxTrack) -> tuple[int, int, int, str]:
    """Sortierschlüssel für dedupe_by_soundcloud_id (kleiner = bevorzugt):
    0. getaggt (t.key.strip() nicht leer ODER t.bpm is not None) -> 0, sonst 1,
    1. Stem ohne "_<Ziffern>"-Endung (Original vor Kopie) -> 0, sonst 1,
    2. tieferer Pfad zuerst -> negative Anzahl der Pfadteile,
    3. kleinster path.as_posix()."""
    is_untagged = 0 if (t.key.strip() or t.bpm is not None) else 1
    stem = t.path.stem
    is_copy = 1 if _SCID_SUFFIX_RE.search(stem) else 0
    depth = -len(t.path.parts)
    return (is_untagged, is_copy, depth, t.path.as_posix())


def dedupe_by_soundcloud_id(tracks: list[InboxTrack]) -> list[InboxTrack]:
    """Behält pro SoundCloud-ID (aus path.name) genau einen Track. Gewinner, in dieser Reihenfolge:
    1. getaggt (Key oder BPM vorhanden) vor ungetaggt,
    2. Stem ohne Endung "_<Ziffern>" (Original vor Kopie),
    3. tieferer Pfad (sortierte Datei <BPM>/<Key>/ vor loser Datei im Inbox-Root),
    4. kleinster path.as_posix().
    Tracks ohne ID bleiben unverändert. Die Reihenfolge der übrigen Tracks bleibt erhalten.
    Leere Liste -> leere Liste. Dateien werden nicht gelesen, verschoben oder gelöscht."""
    winners: dict[str, InboxTrack] = {}
    for t in tracks:
        sc_id = t.sc_id or soundcloud_id_from_name(t.path.name)
        if sc_id is None:
            continue
        current = winners.get(sc_id)
        if current is None or _dedupe_sort_key(t) < _dedupe_sort_key(current):
            winners[sc_id] = t

    out: list[InboxTrack] = []
    for t in tracks:
        sc_id = t.sc_id or soundcloud_id_from_name(t.path.name)
        if sc_id is None:
            out.append(t)
        elif winners[sc_id] is t:
            out.append(t)
    return out


def laptop_location(server_path: str | Path, path_map: dict[str, str]) -> str | None:
    """Rekordbox-Location: "file://localhost/" + quote(<Laptop-Pfad>, safe="/:").

    Pfade vorher mit "/" statt "\\"; Präfix passt nur an Pfadgrenzen (/music/inbox passt nicht
    auf /music/inbox2); bei mehreren passenden Präfixen gewinnt das längste; kein Treffer -> None.
    """
    s = str(server_path).replace("\\", "/")
    best_key: str | None = None
    best_len = -1

    for prefix in path_map:
        p = prefix.replace("\\", "/")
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
        return None

    target = path_map[best_key].replace("\\", "/").rstrip("/")
    p = best_key.replace("\\", "/")
    if p == "/":
        rel = s
    else:
        p_clean = p.rstrip("/")
        rel = s[len(p_clean):]

    laptop_path = target + rel
    # NFC (zusammengesetzte Umlaute): Rekordbox findet die Datei sonst nicht wieder,
    # wenn SoundCloud den Namen in NFD geliefert hat ("u" + separates Trema).
    laptop_path = unicodedata.normalize("NFC", laptop_path)
    return "file://localhost/" + quote(laptop_path, safe="/:")


def _parse_bpm(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        val = float(str(raw).strip().replace(",", "."))
        return val if math.isfinite(val) and val > 0 else None
    except (ValueError, TypeError):
        return None


_INBOX_EXTRA_TAGS = (
    cues.FIRST_KICK_TAG,
    cues.DROP_TAG,
    cues.BREAKDOWN_TAG,
    cues.BREAKDOWN_KIND_TAG,
    cues.DROP2_TAG,
    cues.OUTRO_TAG,
    "SCDIGGER_LUFS",
    "SCDIGGER_SC_ID",
)


def _apply_extra_tags(track: InboxTrack, raw_tags: dict[str, str | None]) -> InboxTrack:
    """Überträgt die gelesenen Cue-, LUFS- und SC-ID-Rohwerte auf ein InboxTrack-Objekt."""
    track.first_kick_s = cues._parse_seconds(raw_tags.get(cues.FIRST_KICK_TAG))
    track.drop_s = cues._parse_seconds(raw_tags.get(cues.DROP_TAG))
    track.breakdown_s = cues._parse_seconds(raw_tags.get(cues.BREAKDOWN_TAG))
    raw_kind = raw_tags.get(cues.BREAKDOWN_KIND_TAG)
    track.breakdown_kind = raw_kind.strip() or None if raw_kind is not None else None
    track.drop2_s = cues._parse_seconds(raw_tags.get(cues.DROP2_TAG))
    track.outro_s = cues._parse_seconds(raw_tags.get(cues.OUTRO_TAG))
    track.lufs = _parse_lufs(raw_tags.get("SCDIGGER_LUFS"))
    raw_sc_id = raw_tags.get("SCDIGGER_SC_ID")
    parsed_sc_id: str | None = None
    if raw_sc_id is not None:
        try:
            val = int(str(raw_sc_id).strip())
            if val > 0:
                parsed_sc_id = str(val)
        except (TypeError, ValueError):
            parsed_sc_id = None
    track.sc_id = parsed_sc_id or soundcloud_id_from_name(track.path.name)
    return track


def _read_track(path: Path) -> InboxTrack:
    """Liest Metadaten inkl. Cue-/LUFS-Tags in einem einzigen Mutagen-Zugriff."""
    stat = path.stat()
    added = datetime.fromtimestamp(stat.st_mtime)
    size = stat.st_size

    try:
        import mutagen

        audio = mutagen.File(str(path))
        if audio is None:
            log.warning("mutagen konnte Datei nicht öffnen: %s", path)
            track = InboxTrack(
                path=path,
                title=path.stem,
                artist="",
                genre="",
                bpm=None,
                key="",
                comment="",
                duration_s=0.0,
                size=size,
                added=added,
            )
            return _apply_extra_tags(track, cues.read_string_tags(path, _INBOX_EXTRA_TAGS))

        raw_len = getattr(audio.info, "length", None) if audio.info else None
        try:
            duration_s = float(raw_len) if raw_len is not None else 0.0
            if not math.isfinite(duration_s) or duration_s < 0:
                duration_s = 0.0
        except (TypeError, ValueError):
            duration_s = 0.0
        ext = path.suffix.lower()

        title = ""
        artist = ""
        genre = ""
        bpm: float | None = None
        key = ""
        comment = ""

        if ext in (".mp3", ".wav", ".aif", ".aiff"):
            tags = audio.tags
            if tags is not None:
                # TIT2, TPE1, TCON, TBPM, TKEY, erstes COMM
                tit2 = tags.get("TIT2")
                if tit2 and getattr(tit2, "text", None):
                    title = str(tit2.text[0]).strip()
                tpe1 = tags.get("TPE1")
                if tpe1 and getattr(tpe1, "text", None):
                    artist = str(tpe1.text[0]).strip()
                tcon = tags.get("TCON")
                if tcon and getattr(tcon, "text", None):
                    genre = str(tcon.text[0]).strip()
                tbpm = tags.get("TBPM")
                if tbpm and getattr(tbpm, "text", None):
                    bpm = _parse_bpm(tbpm.text[0])
                tkey = tags.get("TKEY")
                if tkey and getattr(tkey, "text", None):
                    key = str(tkey.text[0]).strip()

                if hasattr(tags, "getall"):
                    comms = tags.getall("COMM")
                    if comms and getattr(comms[0], "text", None):
                        comment = str(comms[0].text[0]).strip()
                else:
                    for k, v in tags.items():
                        if k.startswith("COMM") and getattr(v, "text", None):
                            comment = str(v.text[0]).strip()
                            break

        elif ext == ".flac":
            # FLAC title, artist, genre, bpm, initialkey, comment
            def _flac(k: str) -> str:
                vals = audio.get(k)
                if vals:
                    return str(vals[0]).strip()
                return ""

            title = _flac("title")
            artist = _flac("artist")
            genre = _flac("genre")
            bpm = _parse_bpm(_flac("bpm"))
            key = _flac("initialkey")
            comment = _flac("comment")

        elif ext == ".m4a":
            # M4A ©nam, ©ART, ©gen, tmpo, ©cmt
            def _mp4(k: str) -> str:
                vals = audio.get(k)
                if vals:
                    return str(vals[0]).strip()
                return ""

            title = _mp4("\xa9nam")
            artist = _mp4("\xa9ART")
            genre = _mp4("\xa9gen")
            tmpo_vals = audio.get("tmpo")
            if tmpo_vals:
                bpm = _parse_bpm(tmpo_vals[0])
            comment = _mp4("\xa9cmt")

        if not title:
            title = path.stem

        track = InboxTrack(
            path=path,
            title=title,
            artist=artist,
            genre=genre,
            bpm=bpm,
            key=key,
            comment=comment,
            duration_s=duration_s,
            size=size,
            added=added,
        )
        return _apply_extra_tags(track, cues.extract_string_tags(audio, ext, _INBOX_EXTRA_TAGS))

    except Exception as e:
        log.warning("Nicht lesbare Datei %s: %s", path, e)
        return InboxTrack(
            path=path,
            title=path.stem,
            artist="",
            genre="",
            bpm=None,
            key="",
            comment="",
            duration_s=0.0,
            size=size,
            added=added,
        )


def scan_inbox(inbox: Path) -> list[InboxTrack]:
    """Rekursiv alle Dateien mit Endung aus KINDS, sortiert nach relativem Pfad (as_posix).

    Übersprungen wird alles, bei dem IRGENDEIN Pfadteil unterhalb der Inbox mit "_rejected", ".",
    "_dl_" oder ".cloud-tmp" beginnt (Abgelehntes, Temp-Dateien und -Ordner).
    Tags per mutagen: ID3 (MP3/WAV/AIFF) TIT2, TPE1, TCON, TBPM, TKEY, erstes COMM;
    FLAC title, artist, genre, bpm, initialkey, comment; M4A ©nam, ©ART, ©gen, tmpo, ©cmt.
    Dazu die Cue-Tags aus cues.py: SCDIGGER_FIRST_KICK, SCDIGGER_DROP, SCDIGGER_BREAKDOWN
    und SCDIGGER_BREAKDOWN_KIND (fehlend -> None). Ebenso SCDIGGER_DROP2 (zweiter Drop) und
    SCDIGGER_LUFS (integrierte Lautheit, z. B. "-7.5"; fehlend/unlesbar -> None).
    Fehlende Texte -> "", Titel fällt auf den Dateinamen ohne Endung zurück, BPM nicht lesbar -> None.
    Dauer aus mutagen info.length. Nicht lesbare Datei: log.warning, Eintrag mit Dateiname als Titel.
    """
    inbox = Path(inbox)
    if not inbox.exists():
        return []

    valid_paths: list[Path] = []
    for root, dirs, files in os.walk(inbox):
        root_path = Path(root)
        try:
            rel_root = root_path.relative_to(inbox)
        except ValueError:
            continue

        if any(any(part.startswith(pfx) for pfx in _SKIP_PREFIXES) for part in rel_root.parts):
            continue

        # Prune dirs in place
        dirs[:] = [d for d in dirs if not any(d.startswith(pfx) for pfx in _SKIP_PREFIXES)]

        for f in files:
            if any(f.startswith(pfx) for pfx in _SKIP_PREFIXES):
                continue
            file_path = root_path / f
            if file_path.suffix.lower() in KINDS:
                valid_paths.append(file_path)

    valid_paths.sort(key=lambda p: p.relative_to(inbox).as_posix())
    return [_read_track(p) for p in valid_paths]


def _parse_lufs(raw: str | None) -> float | None:
    """Parst einen LUFS-Wert aus einem Tag. Anders als cues._parse_seconds sind negative
    Werte gültig (z. B. "-7.5"); fehlend, unlesbar oder nicht-finit -> None."""
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


_CAMELOT_RE = re.compile(r"^(?:[1-9]|1[0-2])[AB]$")


def _camelot_sort_key(name: str) -> tuple[int, str]:
    """Sortierschlüssel für Camelot-Playlist-Namen: Zahl, dann Buchstabe; "unbekannt" zuletzt."""
    if name == "unbekannt":
        return (999, name)
    return (int(name[:-1]), name[-1])


def _bpm_sort_key(name: str) -> tuple[int, int]:
    """Sortierschlüssel für BPM-Playlist-Namen: untere Grenze als Zahl; "unbekannt" zuletzt."""
    if name == "unbekannt":
        return (1, 0)
    return (0, int(name.split("-", 1)[0]))


def _playlist_folder(parent: ET.Element, name: str,
                      groups: list[tuple[str, list[str]]]) -> None:
    """Ordner (Type="0") mit Playlists (Type="1" KeyType="0") an parent anhängen.

    groups ist eine Liste (Playlist-Name, Liste von TrackIDs) in gewünschter Reihenfolge.
    """
    folder_node = ET.SubElement(parent, "NODE", {
        "Type": "0",
        "Name": name,
        "Count": str(len(groups)),
    })
    for pl_name, t_ids in groups:
        pl_node = ET.SubElement(folder_node, "NODE", {
            "Name": pl_name,
            "Type": "1",
            "KeyType": "0",
            "Entries": str(len(t_ids)),
        })
        for tid in t_ids:
            ET.SubElement(pl_node, "TRACK", {"Key": tid})


HOT_CUE_LAYOUT_LEGACY = "legacy"
HOT_CUE_LAYOUT_STANDARD_8PAD = "standard_8pad"


def _beat_s(track: InboxTrack) -> float | None:
    """Beatlänge in Sekunden aus bpm; None, wenn bpm fehlt oder <= 0 ist."""
    bpm = _finite_pos(track.bpm)
    if bpm is None:
        return None
    return 60.0 / bpm


def _break_name(track: InboxTrack) -> str:
    """Cue-Name für den Breakdown: "Break (Groove)" bzw. "Break (Silence)"."""
    kind = (track.breakdown_kind or "").strip().lower()
    return "Break (Groove)" if kind == "groove" else "Break (Silence)"


def _phrase_aligned(value: float, track: InboxTrack) -> float:
    """Zeitpunkt auf das 16/32-Beat-Phrasengitter ausrichten. Ohne first_kick_s oder bpm
    bleibt der Wert unverändert (quantize_to_phrase fällt dann auf den Ausgangswert zurück)."""
    if track.first_kick_s is None or track.bpm is None:
        return float(value)
    return phrase.quantize_to_phrase(float(value), float(track.first_kick_s), float(track.bpm))


def _legacy_hot_cues(
    track: InboxTrack,
    *,
    phrase_align: bool,
) -> list[tuple[float, str, str, tuple[str, str, str]]]:
    """Bisheriges Cue-Verhalten: Pad A First Kick, Pad B Drop, Pad C Drop 2, Pad D Breakdown.
    Bei phrase_align werden Drop und Breakdown wie bisher auf das Phrasengitter gezogen."""
    first_kick = _finite_nonneg(track.first_kick_s)
    drop_s = _finite_nonneg(track.drop_s)
    drop2_s = _finite_nonneg(track.drop2_s)
    breakdown_s = _finite_nonneg(track.breakdown_s)
    if phrase_align and first_kick is not None and _finite_pos(track.bpm) is not None:
        if drop_s is not None:
            drop_s = _phrase_aligned(drop_s, track)
        if drop2_s is not None:
            drop2_s = _phrase_aligned(drop2_s, track)
        if breakdown_s is not None:
            breakdown_s = _phrase_aligned(breakdown_s, track)

    cues: list[tuple[float, str, str, tuple[str, str, str]]] = []
    if first_kick is not None:
        cues.append((first_kick, "0", "First Kick", ("0", "255", "0")))
    if drop_s is not None:
        cues.append((drop_s, "1", "Drop", ("255", "165", "0")))
    if drop2_s is not None:
        # Zweiter Drop = Pad C (Num="2"); Rekordbox-Notlauftaste, rot markiert.
        cues.append((drop2_s, "2", "Drop 2", ("255", "0", "0")))
    if breakdown_s is not None:
        cues.append((breakdown_s, "3", _break_name(track), ("255", "255", "0")))
    return cues


def _standard_8pad_hot_cues(
    track: InboxTrack,
    *,
    phrase_align: bool,
) -> list[tuple[float, str, str, tuple[str, str, str]]]:
    """Standardisiertes 8-Pad-Layout A–H mit fester Farbcodierung und semantischen Positionen.

    Damit navigiert der DJ an CDJs/XDJs blind: A/B sind Mix-Einstiege (128 bzw. 64 Beats vor
    Drop 1), C/F die Drops, D ein Loop (Fallback Breakdown), E der Breakdown, G ein Fill und
    H der Mix-Ausstieg. Fehlende Sektionen werden nach fester Hierarchie ersetzt oder das Pad
    entfällt.
    """
    beat_s = _beat_s(track)
    first_kick = float(track.first_kick_s) if track.first_kick_s is not None else None
    kick_floor = first_kick if first_kick is not None else 0.0
    drop_s = float(track.drop_s) if track.drop_s is not None else None

    def aligned(value: float) -> float:
        return _phrase_aligned(value, track) if phrase_align else float(value)

    cues: list[tuple[float, str, str, tuple[str, str, str]]] = []

    # Pad A – Main Entry: 128 Beats vor Drop 1; fehlt die Vorlaufstrecke, tritt der erste
    # Kick an seine Stelle. Entfällt, wenn weder Drop noch erster Kick bekannt sind.
    main_entry: float | None = None
    if drop_s is not None and beat_s is not None:
        main_entry = drop_s - 128.0 * beat_s
    if main_entry is None or (first_kick is not None and main_entry < first_kick):
        main_entry = first_kick
    if main_entry is not None:
        cues.append((max(main_entry, 0.0), "0", "Main Entry", ("0", "255", "0")))

    # Pad B – Late Entry: 64 Beats vor Drop 1, aber nie vor dem ersten Kick.
    if drop_s is not None and beat_s is not None:
        late_entry = drop_s - 64.0 * beat_s
        if late_entry >= kick_floor:
            cues.append((late_entry, "1", "Late Entry", ("255", "255", "0")))

    # Pad C – Drop 1.
    if drop_s is not None:
        cues.append((aligned(drop_s), "2", "Drop 1", ("255", "0", "0")))

    # Pad D – Percussion Loop; ohne Loop übernimmt der Breakdown das Pad (Farbe bleibt Cyan).
    if track.percussion_loop_s is not None:
        cues.append((aligned(float(track.percussion_loop_s)), "3", "Percussion Loop",
                     ("0", "255", "255")))
        # Pad E – Breakdown, nur wenn Pad D den Loop trägt.
        if track.breakdown_s is not None:
            cues.append((aligned(float(track.breakdown_s)), "4", _break_name(track),
                         ("255", "165", "0")))
    elif track.breakdown_s is not None:
        cues.append((aligned(float(track.breakdown_s)), "3", _break_name(track),
                     ("0", "255", "255")))

    # Pad F – Drop 2.
    if track.drop2_s is not None:
        cues.append((aligned(float(track.drop2_s)), "5", "Drop 2", ("255", "0", "0")))

    # Pad G – Snare Fill: fester Zeitpunkt oder 1 Beat vor Drop 1, nie vor dem ersten Kick.
    if drop_s is not None and beat_s is not None:
        snare_fill = (float(track.snare_fill_s) if track.snare_fill_s is not None
                      else drop_s - beat_s)
        if snare_fill >= kick_floor:
            cues.append((aligned(snare_fill), "6", "Snare Fill", ("255", "0", "255")))

    # Pad H – Outro: fester Zeitpunkt oder 64 Beats vor Track-Ende (dann nur, wenn das
    # Track-Ende über allen bekannten Sektionen liegt).
    if track.duration_s and float(track.duration_s) > 0 and beat_s is not None:
        outro: float | None = float(track.outro_s) if track.outro_s is not None else None
        if outro is None:
            candidate = float(track.duration_s) - 64.0 * beat_s
            ceiling = max(drop_s or 0.0, float(track.breakdown_s or 0.0), kick_floor, 0.0)
            if candidate > ceiling:
                outro = candidate
        if outro is not None:
            cues.append((aligned(outro), "7", "Outro", ("255", "255", "255")))

    return cues


def generate_hot_cues(
    track: InboxTrack,
    *,
    layout: str = HOT_CUE_LAYOUT_STANDARD_8PAD,
    phrase_align: bool = False,
) -> list[tuple[float, str, str, tuple[str, str, str]]]:
    """Erzeugt die Hot-Cue-Punkte eines Tracks als Liste (start_s, pad_num, name, color_rgb).

    start_s: Zeitstempel in Sekunden; pad_num: Num-Attribut ("0" bis "7" = Pad A bis H);
    name: Beschriftung; color_rgb: RGB-Tripel als Strings.
    layout="legacy" behält das bisherige Verhalten (First Kick, Drop, Drop 2, Breakdown),
    layout="standard_8pad" das standardisierte 8-Pad-Layout A–H. Ein unbekanntes layout loggt
    eine Warnung und fällt auf "legacy" zurück. phrase_align=True richtet die Sektions-Cues auf
    das 16/32-Beat-Phrasengitter aus (nur wirksam mit first_kick_s und bpm).
    """
    if layout == HOT_CUE_LAYOUT_LEGACY:
        return _legacy_hot_cues(track, phrase_align=phrase_align)
    if layout == HOT_CUE_LAYOUT_STANDARD_8PAD:
        return _standard_8pad_hot_cues(track, phrase_align=phrase_align)
    log.warning("Unbekanntes hot_cue_layout %r – fällt auf %r zurück",
                layout, HOT_CUE_LAYOUT_LEGACY)
    return _legacy_hot_cues(track, phrase_align=phrase_align)


@dataclass
class RekordboxExportOptions:
    """Gebündelte Optionen für den Rekordbox-XML-Export (Inbox und Sammlung)."""

    bpm_bucket_size: int | None = None
    by_key: bool = False
    hot_cues: bool = True
    memory_cues: bool = True
    by_style: bool = False
    by_subgenre: bool = False
    by_version: bool = False
    style_colors: bool = False
    style_comments: bool = False
    phrase_align_cues: bool = False
    grid_anchor: bool = True
    matrix_colors: bool = False
    compact_style_comments: bool = False
    active_loop: bool = False
    phrase_warning: bool = False
    active_loop_beats: int = 16
    hot_cue_layout: str = HOT_CUE_LAYOUT_LEGACY
    stable_track_ids: bool = False
    include_weekly_playlists: bool = True

    @classmethod
    def from_config(
        cls,
        cfg: Config,
        *,
        require_cues_enabled: bool = True,
    ) -> RekordboxExportOptions:
        """Liest Export-Optionen defensiv aus cfg["rekordbox"] und cfg["organize"]."""
        raw = cfg if isinstance(cfg, dict) else getattr(cfg, "raw", None)
        rb_cfg = raw.get("rekordbox") if isinstance(raw, dict) else None
        if not isinstance(rb_cfg, dict):
            rb_cfg = {}

        org_cfg = raw.get("organize") if isinstance(raw, dict) else None
        if not isinstance(org_cfg, dict):
            org_cfg = {}

        bpm_bucket_size: int | None = None
        if rb_cfg.get("playlists_by_bpm"):
            raw_size: Any = org_cfg.get("bpm_bucket_size")
            if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 1:
                raw_size = organize._BPM_BUCKET_SIZE
            bpm_bucket_size = raw_size

        raw_hot = rb_cfg.get("cues_as_hotcues", True)
        raw_mem = rb_cfg.get("cues_as_memory", True)
        hot_cues = True if raw_hot is None else bool(raw_hot)
        memory_cues = True if raw_mem is None else bool(raw_mem)
        if require_cues_enabled and not rb_cfg.get("cues_enabled"):
            # cues_enabled=False schaltet alle Cue-Marken ab; der Beatgrid-Anker bleibt.
            hot_cues = False
            memory_cues = False

        raw_grid = rb_cfg.get("grid_anchor", True)
        grid_anchor = True if raw_grid is None else bool(raw_grid)

        raw_loop_beats: Any = rb_cfg.get("active_loop_beats", 16)
        if isinstance(raw_loop_beats, bool) or not isinstance(raw_loop_beats, int) \
                or raw_loop_beats < 1:
            raw_loop_beats = 16

        raw_layout: Any = rb_cfg.get("hot_cue_layout", HOT_CUE_LAYOUT_LEGACY)
        hot_cue_layout = raw_layout.strip() if isinstance(raw_layout, str) else ""
        if not hot_cue_layout:
            hot_cue_layout = HOT_CUE_LAYOUT_LEGACY

        return cls(
            bpm_bucket_size=bpm_bucket_size,
            by_key=bool(rb_cfg.get("playlists_by_key", False)),
            hot_cues=hot_cues,
            memory_cues=memory_cues,
            by_style=bool(rb_cfg.get("playlists_by_style", False)),
            by_subgenre=bool(rb_cfg.get("playlists_by_subgenre", False)),
            by_version=bool(rb_cfg.get("playlists_by_version", False)),
            style_colors=bool(rb_cfg.get("style_colors", False)),
            style_comments=bool(rb_cfg.get("style_comments", False)),
            phrase_align_cues=bool(rb_cfg.get("cues_phrase_align", False)),
            grid_anchor=grid_anchor,
            matrix_colors=bool(rb_cfg.get("matrix_colors", False)),
            compact_style_comments=bool(rb_cfg.get("compact_style_comments", False)),
            active_loop=bool(rb_cfg.get("active_loop", False)),
            phrase_warning=bool(rb_cfg.get("phrase_warning", False)),
            active_loop_beats=raw_loop_beats,
            hot_cue_layout=hot_cue_layout,
            stable_track_ids=bool(rb_cfg.get("stable_track_ids", False)),
            include_weekly_playlists=True,
        )


def _assign_track_id(
    track: InboxTrack,
    loc: str,
    used_ids: set[str],
    seq_index: int,
    *,
    stable: bool,
) -> str:
    """Vergibt eine eindeutige positive Integer-TrackID (sequenziell oder stabil)."""
    if not stable:
        tid = str(seq_index)
        used_ids.add(tid)
        return tid

    sc_id = soundcloud_id_from_name(track.path.name)
    if sc_id is not None:
        try:
            sc_num = int(sc_id)
            if sc_num > 0:
                candidate = str(sc_num)
                if candidate not in used_ids:
                    used_ids.add(candidate)
                    return candidate
        except ValueError:
            pass

    digest = hashlib.sha256(loc.encode("utf-8")).digest()
    val = (int.from_bytes(digest[:4], "big") & 0x7FFFFFFF) or 1
    while str(val) in used_ids:
        val = ((val + 1) & 0x7FFFFFFF) or 1
    tid = str(val)
    used_ids.add(tid)
    return tid


def _append_track_node(
    coll: ET.Element,
    track_id: str,
    t: InboxTrack,
    loc: str,
    opts: RekordboxExportOptions,
) -> ET.Element:
    """Hängt einen vollständigen <TRACK>-Knoten inkl. TEMPO und POSITION_MARK an coll."""
    safe_dur = _finite_nonneg(t.duration_s) or 0.0
    safe_bpm = _finite_pos(t.bpm)
    safe_lufs = t.lufs if (t.lufs is not None and math.isfinite(t.lufs)) else None
    attr = {
        "TrackID": track_id,
        "Name": _xml_safe(t.title),
        "Artist": _xml_safe(t.artist),
        "Genre": _xml_safe(t.genre),
        "Kind": KINDS.get(t.path.suffix.lower(), ""),
        "Size": str(t.size),
        "TotalTime": str(int(round(safe_dur))),
        "DateAdded": t.added.strftime("%Y-%m-%d"),
        "Comments": _xml_safe(t.comment),
        "Tonality": _xml_safe(t.key),
        "Location": _xml_safe(loc),
    }
    if safe_bpm is not None:
        attr["AverageBpm"] = f"{safe_bpm:.2f}"
    if opts.style_colors or opts.style_comments or opts.matrix_colors or opts.compact_style_comments:
        analysis = classify_track(
            bpm=safe_bpm,
            title=t.title,
            tags=[t.genre] if t.genre else None,
        )
        if opts.matrix_colors:
            color = recommend_rekordbox_color(analysis, by_matrix=True)
        elif opts.style_colors:
            color = recommend_rekordbox_color(analysis)
        else:
            color = "None"
        if color != "None":
            attr["Colour"] = color
        if opts.compact_style_comments:
            attr["Comments"] = _xml_safe(format_compact_rekordbox_comment(
                analysis,
                bpm=safe_bpm,
                key_camelot=t.key or None,
                drop1_s=_finite_nonneg(t.drop_s),
                drop2_s=_finite_nonneg(t.drop2_s),
                lufs=safe_lufs,
            ))
        elif opts.style_comments:
            comment_txt = format_rekordbox_comment(
                analysis, bpm=safe_bpm, key_camelot=t.key or None
            )
            if t.breakdown_kind:
                kind = t.breakdown_kind.strip().lower()
                kind_label = "Groove" if kind == "groove" else "Silence"
                comment_txt = f"{comment_txt} · Break: {kind_label}"
            attr["Comments"] = _xml_safe(comment_txt)

    track_node = ET.SubElement(coll, "TRACK", attr)

    # Beatgrid-Anker vor den Cue-Marken: Rekordbox verankert Takt 1/Beat 1 damit exakt
    # auf der Kick-Transient (bei 150+ BPM versetzt die Transienten-Erkennung das Raster).
    kick_s = _finite_nonneg(t.first_kick_s)
    if opts.grid_anchor and kick_s is not None and safe_bpm is not None:
        ET.SubElement(track_node, "TEMPO", {
            "Beginning": f"{kick_s:.3f}",
            "Bpm": f"{safe_bpm:.2f}",
            "Metro": "4/4",
            "Battito": "1",
        })

    # Unquantisierte Roh-Zeitpunkte für phrase_warning aufheben, damit ein durch
    # phrase_align_cues verschobener Cue den Warn-Check nicht stumm umgeht.
    raw_drop_s = _finite_nonneg(t.drop_s)
    raw_breakdown_s = _finite_nonneg(t.breakdown_s)
    raw_drop2_s = _finite_nonneg(t.drop2_s)

    cue_points = generate_hot_cues(
        t, layout=opts.hot_cue_layout, phrase_align=opts.phrase_align_cues
    )

    # Chronologisch nach Start; bei gleichem Zeitstempel steht der Hot Cue vor dem Memory Cue.
    marks: list[tuple[float, int, str, str, tuple[str, str, str] | None]] = []
    for start_s, pad, name, color in cue_points:
        if not math.isfinite(start_s) or start_s < 0:
            continue
        if opts.hot_cues:
            marks.append((start_s, 0, name, pad, color))
        if opts.memory_cues:
            marks.append((start_s, 1, name, "-1", None))

    # Warn-Memory-Cues an Strukturbrüchen außerhalb des 16/32-Beat-Phrasengitters (immer Rohwerte!).
    if opts.phrase_warning and opts.memory_cues and kick_s is not None and safe_bpm is not None:
        for event_s in (raw_drop_s, raw_breakdown_s, raw_drop2_s):
            if event_s is None:
                continue
            if phrase.is_off_phrase(event_s, kick_s, safe_bpm):
                marks.append((event_s, 1, "⚠️ Off-Phrase", "-1", ("255", "0", "0")))

    marks.sort(key=lambda m: (m[0], m[1]))

    for start_s, _is_memory, name, num, color in marks:
        mark_attr = {"Name": _xml_safe(name), "Type": "0", "Start": f"{start_s:.3f}", "Num": num}
        if color is not None:
            mark_attr["Red"], mark_attr["Green"], mark_attr["Blue"] = color
        ET.SubElement(track_node, "POSITION_MARK", mark_attr)

    # Notbremse: aktiver Memory Loop am Track-Ende, an der 4-Beat-Taktgrenze ausgerichtet.
    if opts.active_loop and safe_bpm is not None and safe_dur > 0:
        loop_beats = int(opts.active_loop_beats)
        if loop_beats > 0:
            beat_s = 60.0 / safe_bpm
            loop_len = loop_beats * beat_s
            if safe_dur > loop_len:
                kick = kick_s if kick_s is not None else 0.0
                raw_start = safe_dur - loop_len
                bar_index = math.floor((raw_start - kick) / (4.0 * beat_s))
                start_s = kick + bar_index * 4.0 * beat_s
                if start_s < 0.0:
                    # Bei kurzem Track / spätem First Kick nie negativen Zeitstempel schreiben.
                    start_s = max(0.0, raw_start)
                end_s = start_s + loop_len
                ET.SubElement(track_node, "POSITION_MARK", {
                    "Name": "Active Loop",
                    "Type": "4",
                    "Start": f"{start_s:.3f}",
                    "End": f"{end_s:.3f}",
                    "Num": "-1",
                    "Active": "1",
                })

    return track_node


def _build_playlists_node(
    root: ET.Element,
    mapped: list[tuple[str, InboxTrack, str]],
    opts: RekordboxExportOptions,
) -> ET.Element:
    """Erzeugt <PLAYLISTS> mit ROOT > sc-digger und allen aktivierten Unterordnern."""
    playlists = ET.SubElement(root, "PLAYLISTS")
    top = ET.SubElement(playlists, "NODE", {"Type": "0", "Name": "ROOT", "Count": "1"})
    folder = ET.SubElement(top, "NODE", {
        "Type": "0",
        "Name": "sc-digger",
        "Count": "0",
    })

    week_count = 0
    if opts.include_weekly_playlists:
        weeks_dict: dict[tuple[int, int], list[str]] = {}
        for track_id, t, _ in mapped:
            iso = t.added.isocalendar()
            week_key = (iso[0], iso[1])
            weeks_dict.setdefault(week_key, []).append(track_id)

        sorted_weeks = sorted(weeks_dict.keys(), reverse=True)
        week_count = len(sorted_weeks)
        for year, week in sorted_weeks:
            t_ids = weeks_dict[(year, week)]
            week_node = ET.SubElement(folder, "NODE", {
                "Name": f"KW {week:02d}/{year}",
                "Type": "1",
                "KeyType": "0",
                "Entries": str(len(t_ids)),
            })
            for tid in t_ids:
                ET.SubElement(week_node, "TRACK", {"Key": tid})

    extra_folders = 0

    if opts.bpm_bucket_size:
        bpm_dict: dict[str, list[str]] = {}
        for track_id, t, _ in mapped:
            label = organize._bpm_bucket(t.bpm, opts.bpm_bucket_size)
            if label == organize._bpm_bucket(None, opts.bpm_bucket_size):
                label = "unbekannt"
            bpm_dict.setdefault(label, []).append(track_id)
        if bpm_dict:
            groups = sorted(bpm_dict.items(), key=lambda kv: _bpm_sort_key(kv[0]))
            _playlist_folder(folder, "BPM", groups)
            extra_folders += 1

    if opts.by_key:
        key_dict: dict[str, list[str]] = {}
        for track_id, t, _ in mapped:
            name = t.key.strip().upper()
            label = name if _CAMELOT_RE.match(name) else "unbekannt"
            key_dict.setdefault(label, []).append(track_id)
        if key_dict:
            groups = sorted(key_dict.items(), key=lambda kv: _camelot_sort_key(kv[0]))
            _playlist_folder(folder, "Key", groups)
            extra_folders += 1

    analyses: dict[str, Any] = {}
    if opts.by_style or opts.by_subgenre or opts.by_version:
        for track_id, t, _ in mapped:
            analyses[track_id] = classify_track(
                bpm=t.bpm,
                title=t.title,
                tags=[t.genre] if t.genre else None,
            )

    if opts.by_style:
        cluster_dict: dict[StyleCluster, list[str]] = {}
        for track_id, t, _ in mapped:
            cluster_dict.setdefault(analyses[track_id].cluster, []).append(track_id)
        groups = [(name, cluster_dict[cluster]) for cluster, name in STYLE_CLUSTER_PLAYLISTS
                  if cluster_dict.get(cluster)]
        if groups:
            _playlist_folder(folder, "Stile", groups)
            extra_folders += 1

    if opts.by_subgenre:
        subgenre_dict: dict[Subgenre, list[str]] = {}
        for track_id, t, _ in mapped:
            subgenre_dict.setdefault(analyses[track_id].subgenre, []).append(track_id)
        groups = [(name, subgenre_dict[subgenre]) for subgenre, name in SUBGENRE_PLAYLISTS
                  if subgenre_dict.get(subgenre)]
        if groups:
            _playlist_folder(folder, "Subgenres", groups)
            extra_folders += 1

    if opts.by_version:
        version_dict: dict[VersionType, list[str]] = {}
        for track_id, t, _ in mapped:
            version_dict.setdefault(analyses[track_id].version_type, []).append(track_id)
        groups = [(name, version_dict[vt]) for vt, name in VERSION_TYPE_PLAYLISTS
                  if version_dict.get(vt)]
        if groups:
            _playlist_folder(folder, "Versionen", groups)
            extra_folders += 1

    folder.set("Count", str(week_count + extra_folders))
    return playlists


def build_xml_with_options(
    tracks: list[InboxTrack],
    path_map: dict[str, str],
    opts: RekordboxExportOptions,
    now: datetime | None = None,
    *,
    dedupe: bool = True,
) -> tuple[str, int]:
    """Erzeugt Rekordbox-XML aus tracks + Optionen und gibt (xml_str, mapped_count) zurück."""
    source_tracks = dedupe_by_soundcloud_id(tracks) if dedupe else tracks
    mapped: list[tuple[str, InboxTrack, str]] = []
    used_ids: set[str] = set()
    for t in source_tracks:
        loc = laptop_location(t.path, path_map)
        if loc is not None:
            track_id = _assign_track_id(
                t, loc, used_ids, len(mapped) + 1, stable=opts.stable_track_ids
            )
            mapped.append((track_id, t, loc))

    root = ET.Element("DJ_PLAYLISTS", {"Version": "1.0.0"})
    ET.SubElement(root, "PRODUCT", {"Name": "rekordbox", "Version": "6.0.0", "Company": "Pioneer DJ"})

    coll = ET.SubElement(root, "COLLECTION", {"Entries": str(len(mapped))})
    for track_id, t, loc in mapped:
        _append_track_node(coll, track_id, t, loc, opts)

    _build_playlists_node(root, mapped, opts)

    xml_str = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return xml_str, len(mapped)


def build_xml(tracks: list[InboxTrack], path_map: dict[str, str], now: datetime | None = None,
              *, bpm_bucket_size: int | None = None, by_key: bool = False,
              hot_cues: bool = True, memory_cues: bool = True,
              by_style: bool = False, by_subgenre: bool = False, by_version: bool = False,
              style_colors: bool = False, style_comments: bool = False,
              phrase_align_cues: bool = False, grid_anchor: bool = True,
              matrix_colors: bool = False, compact_style_comments: bool = False,
              active_loop: bool = False, phrase_warning: bool = False,
              active_loop_beats: int = 16, hot_cue_layout: str = "legacy",
              stable_track_ids: bool = False,
              include_weekly_playlists: bool = True) -> str:
    """<?xml version="1.0" encoding="UTF-8"?> + DJ_PLAYLISTS Version="1.0.0" mit PRODUCT,
    COLLECTION und PLAYLISTS. Tracks ohne Location (nicht gemappt) werden weggelassen.
    COLLECTION Entries = Anzahl; TRACK-Attribute: TrackID (1, 2, … in Eingabereihenfolge,
    bei stable_track_ids=True deterministisch über sc_id/Location), Name,
    Artist, Genre, Kind, Size, TotalTime (ganze Sekunden, gerundet), DateAdded (YYYY-MM-DD),
    Comments, Tonality, Location, AverageBpm (f"{bpm:.2f}", nur wenn bpm nicht None).
    PLAYLISTS: NODE Type="0" Name="ROOT" Count="1" > NODE Type="0" Name="sc-digger" Count=<Kinder>
    > je Woche NODE Name="KW {Woche:02d}/{Jahr}" Type="1" KeyType="0" Entries=<n> mit
    ``<TRACK Key="<TrackID>"/>`` in Eingabereihenfolge. Woche/Jahr = ISO-Kalenderwoche von added,
    neueste Woche zuerst. Alle Attributwerte korrekt XML-maskiert. now: optional, derzeit ungenutzt.
    """
    opts = RekordboxExportOptions(
        bpm_bucket_size=bpm_bucket_size,
        by_key=by_key,
        hot_cues=hot_cues,
        memory_cues=memory_cues,
        by_style=by_style,
        by_subgenre=by_subgenre,
        by_version=by_version,
        style_colors=style_colors,
        style_comments=style_comments,
        phrase_align_cues=phrase_align_cues,
        grid_anchor=grid_anchor,
        matrix_colors=matrix_colors,
        compact_style_comments=compact_style_comments,
        active_loop=active_loop,
        phrase_warning=phrase_warning,
        active_loop_beats=active_loop_beats,
        hot_cue_layout=hot_cue_layout,
        stable_track_ids=stable_track_ids,
        include_weekly_playlists=include_weekly_playlists,
    )
    xml_str, _ = build_xml_with_options(tracks, path_map, opts, now=now, dedupe=True)
    return xml_str


def _collection_entries_count(root: ET.Element) -> int:
    """Liest COLLECTION/@Entries (Fallback auf Anzahl der TRACK-Elemente)."""
    coll = root.find("COLLECTION")
    if coll is None:
        return 0
    raw_entries = coll.get("Entries")
    if raw_entries is not None:
        try:
            return int(raw_entries)
        except ValueError:
            pass
    return len(coll.findall("TRACK"))


def write_xml_atomic(
    xml_content: str,
    xml_path: Path,
    *,
    backup: bool = True,
    guard_empty_overwrite: bool = True,
) -> Path:
    """Validiert xml_content, sichert optional eine bestehende Datei nach .bak und schreibt atomar.

    1. Parst xml_content vor jedem Dateizugriff per ET.fromstring (ungültig -> ValueError).
    2. Bei guard_empty_overwrite=True: existiert xml_path bereits mit Entries > 0 und hat das
       neue XML Entries == 0 -> ValueError (schützt vor leerem Export bei ungemounteter Inbox).
    3. Schreibt UTF-8 in eine versteckte Temp-Datei im Zielordner + flush + os.fsync.
    4. Bei backup=True und existierender xml_path: kopiert bestehende Datei atomar nach <xml_path>.bak.
    5. Ersetzt xml_path atomar per os.replace und räumt Temp-Dateien im finally auf.
    """
    xml_path = Path(xml_path)
    try:
        new_root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        raise ValueError(f"Ungültiges XML: {e}") from e

    if guard_empty_overwrite and xml_path.is_file():
        new_entries = _collection_entries_count(new_root)
        if new_entries == 0:
            try:
                existing_content = xml_path.read_text(encoding="utf-8-sig")
                existing_root = ET.fromstring(existing_content.lstrip("\ufeff"))
                existing_entries = _collection_entries_count(existing_root)
            except Exception:
                existing_entries = 0
            if existing_entries > 0:
                raise ValueError(
                    f"Empty-Overwrite-Guard: bestehende XML {xml_path} enthält "
                    f"{existing_entries} Tracks, neuer Export ist leer"
                )

    target_dir = xml_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    bak_tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=".", suffix=".xml.tmp")
        tmp_path = Path(tmp_name)
        with open(fd, "w", encoding="utf-8") as f:
            f.write(xml_content)
            f.flush()
            os.fsync(f.fileno())

        if backup and xml_path.is_file():
            bak_path = xml_path.with_name(xml_path.name + ".bak")
            bak_fd, bak_tmp_name = tempfile.mkstemp(
                dir=target_dir, prefix=".", suffix=".bak.tmp"
            )
            bak_tmp_path = Path(bak_tmp_name)
            existing_bytes = xml_path.read_bytes()
            with open(bak_fd, "wb") as bf:
                bf.write(existing_bytes)
                bf.flush()
                os.fsync(bf.fileno())
            os.replace(bak_tmp_path, bak_path)
            bak_tmp_path = None

        os.replace(tmp_path, xml_path)
        tmp_path = None
        return xml_path
    finally:
        for leftover in (tmp_path, bak_tmp_path):
            if leftover is not None and leftover.exists():
                try:
                    leftover.unlink()
                except OSError:
                    pass


def _copy_element(elem: ET.Element) -> ET.Element:
    """Tiefe Kopie eines ET.Element ohne ElementTree-Mutationen am Original."""
    return ET.fromstring(ET.tostring(elem, encoding="unicode"))


def _collect_referenced_keys(node: ET.Element, out: list[str]) -> None:
    """Sammelt alle <TRACK Key="..."/>-Werte innerhalb eines Playlist-Knotens in Reihenfolge."""
    for child in node:
        if child.tag == "TRACK":
            key = child.get("Key")
            if key:
                out.append(key)
        elif child.tag == "NODE":
            _collect_referenced_keys(child, out)


def _remap_playlist_node(node: ET.Element, id_map: dict[str, str]) -> None:
    """Schreibt <TRACK Key="..."/> in node rekursiv um und aktualisiert Entries."""
    if node.get("Type") == "1":
        kept_children: list[ET.Element] = []
        for child in list(node):
            if child.tag == "TRACK":
                old_key = child.get("Key") or ""
                new_key = id_map.get(old_key)
                if new_key is not None:
                    child.set("Key", new_key)
                    kept_children.append(child)
            else:
                kept_children.append(child)
        node[:] = kept_children
        node.set("Entries", str(sum(1 for c in kept_children if c.tag == "TRACK")))
        return

    for child in node:
        if child.tag == "NODE":
            _remap_playlist_node(child, id_map)


def merge_rekordbox_xml(new_xml: str, existing_xml: str) -> str:
    """Führt eine bestehende Rekordbox-XML mit dem neuen sc-digger-Export zusammen.

    Behält alle Nicht-sc-digger-Ordner/-Playlists unter ROOT und deren zugehörige TRACKs
    (gematcht über Location), ersetzt den Ordner sc-digger komplett durch den neuen Stand,
    remappt alle TrackIDs/Keys kollisionsfrei und aktualisiert COLLECTION/@Entries & ROOT/@Count.
    """
    new_root = ET.fromstring(new_xml.lstrip("\ufeff"))
    old_root = ET.fromstring(existing_xml.lstrip("\ufeff"))

    new_coll = new_root.find("COLLECTION")
    old_coll = old_root.find("COLLECTION")
    if new_coll is None:
        return new_xml

    merged_root = ET.Element("DJ_PLAYLISTS", new_root.attrib or {"Version": "1.0.0"})
    product = new_root.find("PRODUCT")
    if product is not None:
        merged_root.append(_copy_element(product))
    else:
        ET.SubElement(merged_root, "PRODUCT", {
            "Name": "rekordbox", "Version": "6.0.0", "Company": "Pioneer DJ"
        })

    merged_coll = ET.SubElement(merged_root, "COLLECTION", {"Entries": "0"})

    used_ids: set[str] = set()
    loc_to_final_id: dict[str, str] = {}
    next_seq = 1

    def _next_free_id() -> str:
        nonlocal next_seq
        while str(next_seq) in used_ids:
            next_seq += 1
        tid = str(next_seq)
        next_seq += 1
        used_ids.add(tid)
        return tid

    # 1. Alle neuen sc-digger-Tracks übernehmen und ihre TrackIDs registrieren.
    new_id_map: dict[str, str] = {}
    for track_el in new_coll.findall("TRACK"):
        copied = _copy_element(track_el)
        orig_id = copied.get("TrackID") or ""
        if orig_id and orig_id not in used_ids:
            final_id = orig_id
            used_ids.add(final_id)
        else:
            final_id = _next_free_id()
        copied.set("TrackID", final_id)
        if orig_id:
            new_id_map[orig_id] = final_id
        loc = copied.get("Location") or ""
        if loc:
            loc_to_final_id[loc] = final_id
        merged_coll.append(copied)

    # 2. Bestehende Nicht-sc-digger-Playlists und deren referenzierte Tracks sammeln.
    old_tracks_by_id: dict[str, ET.Element] = {}
    if old_coll is not None:
        for track_el in old_coll.findall("TRACK"):
            tid = track_el.get("TrackID")
            if tid:
                old_tracks_by_id[tid] = track_el

    old_playlists_root = old_root.find("PLAYLISTS/NODE[@Name='ROOT']")
    kept_foreign_nodes: list[ET.Element] = []
    referenced_old_ids: list[str] = []
    if old_playlists_root is not None:
        for node in old_playlists_root.findall("NODE"):
            if node.get("Name") == "sc-digger":
                continue
            node_copy = _copy_element(node)
            kept_foreign_nodes.append(node_copy)
            _collect_referenced_keys(node_copy, referenced_old_ids)

    old_id_map: dict[str, str] = {}
    for old_tid in referenced_old_ids:
        if old_tid in old_id_map:
            continue
        old_track = old_tracks_by_id.get(old_tid)
        if old_track is None:
            continue
        loc = old_track.get("Location") or ""
        if loc and loc in loc_to_final_id:
            old_id_map[old_tid] = loc_to_final_id[loc]
            continue
        copied = _copy_element(old_track)
        if old_tid not in used_ids:
            final_id = old_tid
            used_ids.add(final_id)
        else:
            final_id = _next_free_id()
        copied.set("TrackID", final_id)
        if loc:
            loc_to_final_id[loc] = final_id
        old_id_map[old_tid] = final_id
        merged_coll.append(copied)

    merged_coll.set("Entries", str(len(merged_coll.findall("TRACK"))))

    # 3. PLAYLISTS neu zusammensetzen: zuerst Fremd-Playlists, dann aktueller sc-digger-Ordner.
    merged_playlists = ET.SubElement(merged_root, "PLAYLISTS")
    merged_top = ET.SubElement(merged_playlists, "NODE", {
        "Type": "0", "Name": "ROOT", "Count": "0"
    })

    for foreign_node in kept_foreign_nodes:
        _remap_playlist_node(foreign_node, old_id_map)
        merged_top.append(foreign_node)

    new_sc_folder = new_root.find("PLAYLISTS/NODE[@Name='ROOT']/NODE[@Name='sc-digger']")
    if new_sc_folder is not None:
        sc_copy = _copy_element(new_sc_folder)
        _remap_playlist_node(sc_copy, new_id_map)
        merged_top.append(sc_copy)

    merged_top.set("Count", str(len(merged_top.findall("NODE"))))
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(merged_root, encoding="unicode")


def enrich_tracks_from_db(
    tracks: list[InboxTrack],
    track_db_path: Path | str | None,
) -> None:
    """Ergänzt fehlende Cue-/LUFS-Felder an tracks rein lesend aus der TrackDB (wirft nie)."""
    if not tracks or track_db_path is None:
        return
    db_path = Path(track_db_path)
    if not db_path.is_file():
        return

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(tracks)").fetchall()}
        if "path" not in cols:
            return
        select_cols = ["path"]
        if "rb_cues" in cols:
            select_cols.append("rb_cues")
        if "lufs" in cols:
            select_cols.append("lufs")
        if len(select_cols) == 1:
            return

        by_path: dict[str, InboxTrack] = {}
        for t in tracks:
            by_path[str(t.path)] = t
            try:
                by_path.setdefault(str(t.path.resolve()), t)
            except OSError:
                pass

        path_keys = list(by_path.keys())
        rows_by_path: dict[str, sqlite3.Row] = {}
        chunk_size = 500
        for idx in range(0, len(path_keys), chunk_size):
            chunk = path_keys[idx:idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            sql = f"SELECT {', '.join(select_cols)} FROM tracks WHERE path IN ({placeholders})"
            for row in conn.execute(sql, chunk).fetchall():
                rows_by_path[row["path"]] = row

        for t in tracks:
            row = rows_by_path.get(str(t.path))
            if row is None:
                try:
                    row = rows_by_path.get(str(t.path.resolve()))
                except OSError:
                    row = None
            if row is None:
                continue

            if "lufs" in cols and t.lufs is None:
                lufs_val = row["lufs"]
                if lufs_val is not None:
                    try:
                        f_lufs = float(lufs_val)
                        if math.isfinite(f_lufs):
                            t.lufs = f_lufs
                    except (TypeError, ValueError):
                        pass

            if "rb_cues" in cols and row["rb_cues"]:
                try:
                    cue_list = json.loads(row["rb_cues"])
                except (TypeError, ValueError):
                    continue
                if not isinstance(cue_list, list):
                    continue
                for entry in cue_list:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("name") or "").strip().lower()
                    raw_time = entry.get("time") if entry.get("time") is not None else entry.get("start")
                    val = _finite_nonneg(raw_time)
                    if val is None:
                        continue
                    if name in ("first kick", "main entry") and t.first_kick_s is None:
                        t.first_kick_s = val
                    elif name in ("drop", "drop 1") and t.drop_s is None:
                        t.drop_s = val
                    elif name == "drop 2" and t.drop2_s is None:
                        t.drop2_s = val
                    elif name.startswith("break"):
                        if t.breakdown_s is None:
                            t.breakdown_s = val
                        if t.breakdown_kind is None:
                            if "groove" in name:
                                t.breakdown_kind = "groove"
                            elif "silence" in name:
                                t.breakdown_kind = "silence"
                    elif name == "outro" and t.outro_s is None:
                        t.outro_s = val
    except Exception as e:
        log.debug("DB-Anreicherung für Rekordbox-XML übersprungen: %s", e)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def write_rekordbox_xml(cfg: Config) -> Path | None:
    """Liest cfg["rekordbox"] und download.inbox_dir und schreibt die Rekordbox-XML atomar.

    xml_enabled falsch/fehlt -> None. xml_path innerhalb von download.collection_dir -> log.warning,
    None, nichts geschrieben (Goldene Regel 4). Nutzt RekordboxExportOptions.from_config(cfg),
    enrich_tracks_from_db (rekordbox.enrich_from_db, Standard True), optional merge_rekordbox_xml
    (rekordbox.merge_existing_xml, Standard False) und write_xml_atomic (xml_backup,
    xml_guard_empty_overwrite). Jeder Fehler -> log.warning, None. Wirft nie.
    """
    try:
        try:
            rb_cfg = cfg["rekordbox"]
        except (KeyError, TypeError):
            return None

        if not rb_cfg or not isinstance(rb_cfg, dict):
            return None
        if not rb_cfg.get("xml_enabled"):
            return None

        xml_path_str = rb_cfg.get("xml_path")
        if not xml_path_str:
            return None
        xml_path = Path(xml_path_str)

        try:
            dl_cfg = cfg["download"]
        except (KeyError, TypeError):
            dl_cfg = {}

        coll_dir_str = dl_cfg.get("collection_dir") if isinstance(dl_cfg, dict) else None
        if coll_dir_str:
            coll_dir = Path(coll_dir_str).resolve()
            try:
                target_resolved = xml_path.resolve()
                if target_resolved == coll_dir or target_resolved.is_relative_to(coll_dir):
                    log.warning(
                        "XML-Pfad %s liegt in der geschützten Sammlung %s – abgebrochen (Goldene Regel 4)",
                        xml_path,
                        coll_dir,
                    )
                    return None
            except Exception:
                pass

        inbox_dir_str = dl_cfg.get("inbox_dir") if isinstance(dl_cfg, dict) else None
        if not inbox_dir_str:
            log.warning("Kein inbox_dir in config konfiguriert")
            return None
        inbox_dir = Path(inbox_dir_str)

        path_map = rb_cfg.get("path_map", {})
        tracks = scan_inbox(inbox_dir)

        if bool(rb_cfg.get("enrich_from_db", True)):
            raw_cfg = cfg if isinstance(cfg, dict) else getattr(cfg, "raw", None)
            raw_state = raw_cfg.get("state") if isinstance(raw_cfg, dict) else None
            track_db_path = raw_state.get("track_db_path") if isinstance(raw_state, dict) else None
            enrich_tracks_from_db(tracks, track_db_path)

        if not rb_cfg.get("cues_enabled"):
            # Kein Cue-Export: Drop/Breakdown/Outro verwerfen. first_kick_s bleibt erhalten,
            # weil der Beatgrid-Anker (grid_anchor) unabhängig von den Cue-Marken gesetzt wird.
            for t in tracks:
                t.drop_s = None
                t.drop2_s = None
                t.breakdown_s = None
                t.breakdown_kind = None
                t.outro_s = None

        opts = RekordboxExportOptions.from_config(cfg, require_cues_enabled=True)

        xml_content = build_xml(
            tracks,
            path_map,
            bpm_bucket_size=opts.bpm_bucket_size,
            by_key=opts.by_key,
            hot_cues=opts.hot_cues,
            memory_cues=opts.memory_cues,
            by_style=opts.by_style,
            by_subgenre=opts.by_subgenre,
            by_version=opts.by_version,
            style_colors=opts.style_colors,
            style_comments=opts.style_comments,
            phrase_align_cues=opts.phrase_align_cues,
            grid_anchor=opts.grid_anchor,
            matrix_colors=opts.matrix_colors,
            compact_style_comments=opts.compact_style_comments,
            active_loop=opts.active_loop,
            phrase_warning=opts.phrase_warning,
            active_loop_beats=opts.active_loop_beats,
            hot_cue_layout=opts.hot_cue_layout,
            stable_track_ids=opts.stable_track_ids,
            include_weekly_playlists=opts.include_weekly_playlists,
        )

        if bool(rb_cfg.get("merge_existing_xml", False)) and xml_path.is_file():
            try:
                existing_xml = xml_path.read_text(encoding="utf-8-sig")
                xml_content = merge_rekordbox_xml(xml_content, existing_xml)
            except Exception as e:
                log.warning("Merge mit bestehender Rekordbox-XML fehlgeschlagen (%s): %s", xml_path, e)
                return None

        backup = bool(rb_cfg.get("xml_backup", True))
        guard_empty = bool(rb_cfg.get("xml_guard_empty_overwrite", True))
        write_xml_atomic(
            xml_content,
            xml_path,
            backup=backup,
            guard_empty_overwrite=guard_empty,
        )
        log.info("Rekordbox-XML geschrieben: %s (%d Tracks)", xml_path, len(tracks))
        return xml_path

    except Exception as e:
        log.warning("Fehler beim Erzeugen der Rekordbox-XML: %s", e)
        return None


# ================================================================= Rekordbox-Import (nur lesend)
# Liest einen Rekordbox-XML-Export (den Rückkanal vom DJ-Laptop) und übernimmt Rating,
# Abspielzähler, BPM, Tonart und Cue-Punkte in die TrackDB. Die Audio-Sammlung wird nie
# berührt (Goldene Regel 4); geschrieben wird ausschließlich in tracks.sqlite.

_RATING_STEP = 51  # Rekordbox speichert Sterne als 0..255 in 51er-Schritten
_AUTO_LIKE_MIN_RATING = 4
_AUTO_LIKE_MIN_PLAYS = 2


@dataclass
class RekordboxTrackData:
    location: str                   # Originale Location-URL (file://localhost/...)
    local_path: str                 # Durch Reverse-Mapping aufgelöster lokaler Pfad
    name: str                       # Track-Name
    artist: str                     # Artist
    rating: int | None              # 0..5 Sterne (0->0, 51->1, 102->2, 153->3, 204->4, 255->5)
    play_count: int | None          # PlayCount als int, None falls fehlt
    bpm: float | None               # AverageBpm als float, None falls fehlt
    key: str | None                 # Tonality als str, None falls fehlt
    cues: list[dict[str, Any]]      # POSITION_MARK-Liste (name, type, start, num, ggf. color)


@dataclass
class RekordboxImportSummary:
    total_tracks: int = 0           # Tracks in der Rekordbox-XML
    matched: int = 0                # In der TrackDB gefundene Tracks
    unmatched: int = 0              # Nicht in der TrackDB gefundene Tracks
    ratings_count: int = 0          # Gematchte Tracks mit Rating
    played_count: int = 0           # Gematchte Tracks mit play_count > 0
    auto_likes_count: int = 0       # Neu durch Auto-Like auf 'like' gesetzte Tracks
    matched_by_path: int = 0        # Neu: Treffer über db.get_track_by_path
    matched_by_name: int = 0        # Neu: Treffer erst über den Dateinamen-Fallback


def _decode_location(location: str) -> str:
    """Dekodiert eine Rekordbox-Location-URL zu einem Dateipfad.

    Entfernt das Schema ("file://localhost/" oder "file:///"), Prozent-Escapes (z. B. %20),
    wandelt Backslashes in "/" und normalisiert nach NFC (Umlaute wie beim Export).
    """
    s = str(location).strip()
    for prefix in ("file://localhost/", "file:///"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return unicodedata.normalize("NFC", unquote(s).replace("\\", "/"))


def _apply_reverse_path_map(laptop_path: str, path_map: dict[str, str]) -> str:
    """Übersetzt einen Laptop-Pfad über die Umkehrung von path_map (Server-Pfad -> Laptop-Pfad)
    in einen lokalen Server-Pfad. Präfixe passen nur an Pfadgrenzen; das längste gewinnt.
    Ohne Treffer bleibt der Pfad unverändert."""
    s = laptop_path.replace("\\", "/")
    best_len = -1
    best_server: str | None = None
    for server, laptop in path_map.items():
        prefix = str(laptop).replace("\\", "/").rstrip("/")
        if not prefix:
            continue
        if s == prefix or s.startswith(prefix + "/"):
            if len(prefix) > best_len:
                best_len = len(prefix)
                best_server = str(server).replace("\\", "/").rstrip("/")
    if best_server is None:
        return s
    return unicodedata.normalize("NFC", best_server + s[best_len:])


def _parse_rating(raw: Any) -> int | None:
    """Rekordbox-Rating (0..255) auf 0..5 Sterne runden. Fehlt das Attribut oder ist es
    ungültig -> None (nicht 0: "kein Rating" und "Bewertung 0 Sterne" sind verschieden)."""
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    stars = (value + _RATING_STEP // 2) // _RATING_STEP
    return max(0, min(5, stars))


def _parse_int_attr(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _parse_float_attr(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        return float(str(raw).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


def _parse_position_marks(node: ET.Element) -> list[dict[str, Any]]:
    """Liest die POSITION_MARK-Kinder eines TRACK-Knotens als schlichte Dicts.

    Farbwerte werden nur übernommen, wenn alle drei RGB-Attribute vorhanden sind
    (Memory Cues tragen keine Farbe).
    """
    marks: list[dict[str, Any]] = []
    for mark in node.findall("POSITION_MARK"):
        cue: dict[str, Any] = {
            "name": mark.get("Name") or "",
            "type": _parse_int_attr(mark.get("Type")) or 0,
            "start": _parse_float_attr(mark.get("Start")) or 0.0,
            "num": _parse_int_attr(mark.get("Num")) or 0,
        }
        red = _parse_int_attr(mark.get("Red"))
        green = _parse_int_attr(mark.get("Green"))
        blue = _parse_int_attr(mark.get("Blue"))
        if red is not None and green is not None and blue is not None:
            cue["color"] = {"red": red, "green": green, "blue": blue}
        marks.append(cue)
    return marks


def parse_rekordbox_xml(
    xml_content_or_path: str | Path,
    path_map: dict[str, str] | None = None,
) -> list[RekordboxTrackData]:
    """Parst eine Rekordbox-XML und extrahiert Metadaten aller COLLECTION-Tracks.

    Akzeptiert den XML-Inhalt als String (beginnt nach Leerraum mit "<") oder einen Pfad.
    Dekodiert file://localhost/..., normalisiert Windows/Posix-Pfade und NFC und wendet
    das Reverse-Mapping von path_map an (Laptop-Pfad -> Server-Pfad). Ohne COLLECTION
    oder ohne TRACK-Einträge -> leere Liste. Liest nur, schreibt nie.
    """
    if isinstance(xml_content_or_path, Path):
        content = xml_content_or_path.read_text(encoding="utf-8-sig")
    elif isinstance(xml_content_or_path, str) and not xml_content_or_path.lstrip("\ufeff \t\r\n").startswith("<"):
        content = Path(xml_content_or_path).read_text(encoding="utf-8-sig")
    else:
        content = str(xml_content_or_path).lstrip("\ufeff")

    root = ET.fromstring(content)
    collection = root.find("COLLECTION")
    if collection is None:
        return []

    mapping = path_map or {}
    tracks: list[RekordboxTrackData] = []
    for node in collection.findall("TRACK"):
        location = node.get("Location") or ""
        local_path = _decode_location(location)
        if mapping:
            local_path = _apply_reverse_path_map(local_path, mapping)
        tracks.append(RekordboxTrackData(
            location=location,
            local_path=local_path,
            name=node.get("Name") or "",
            artist=node.get("Artist") or "",
            rating=_parse_rating(node.get("Rating")),
            play_count=_parse_int_attr(node.get("PlayCount")),
            bpm=_parse_float_attr(node.get("AverageBpm")),
            key=node.get("Tonality") or None,
            cues=_parse_position_marks(node),
        ))
    return tracks


def import_rekordbox_xml(
    db: TrackDB,
    xml_path: str | Path,
    path_map: dict[str, str],
    *,
    auto_like: bool = True,
    match_by_name: bool = True,
) -> RekordboxImportSummary:
    """Importiert Metadaten aus einer Rekordbox-XML in die TrackDB.

    Matching-Reihenfolge je Track:
    1. Direkt über db.get_track_by_path(local_path)
    2. Fallback über den Dateinamen: Path(local_path).name via db.get_track_by_filename(...)
    Bei match_by_name=False: nur db.get_track_by_path; db.get_track_by_filename wird nicht
    aufgerufen, ein Track ohne Pfad-Treffer zählt als unmatched und wird nicht geschrieben.
    Bei Treffer werden Rating, PlayCount, BPM, Key und Cues gespeichert; auto_like=True
    setzt bei hoher Bewertung (Rating >= 4 oder Plays >= 2) ein noch leeres Feedback auf
    'like' (nie ein bestehendes). Nicht gefundene Tracks zählen als unmatched und werden
    nicht angelegt. Wiederholtes Einlesen derselben XML ist idempotent.
    """
    parsed = parse_rekordbox_xml(xml_path, path_map)
    summary = RekordboxImportSummary(total_tracks=len(parsed))

    for track in parsed:
        matched_by_path = False
        record = db.get_track_by_path(track.local_path)
        if record is not None:
            matched_by_path = True
        elif match_by_name:
            record = db.get_track_by_filename(Path(track.local_path).name)
        if record is None or record.id is None:
            summary.unmatched += 1
            continue

        summary.matched += 1
        if matched_by_path:
            summary.matched_by_path += 1
        else:
            summary.matched_by_name += 1
        if track.rating is not None:
            summary.ratings_count += 1
        if track.play_count is not None and track.play_count > 0:
            summary.played_count += 1

        # Dieselbe Schwelle wie update_rekordbox_metadata: zählt nur, was dort neu gesetzt wird.
        will_auto_like = (
            auto_like
            and record.feedback is None
            and (
                (track.rating is not None and track.rating >= _AUTO_LIKE_MIN_RATING)
                or (track.play_count is not None and track.play_count >= _AUTO_LIKE_MIN_PLAYS)
            )
        )

        db.update_rekordbox_metadata(
            record.id,
            rb_rating=track.rating,
            rb_play_count=track.play_count,
            rb_bpm=track.bpm,
            rb_key=track.key,
            rb_cues=json.dumps(track.cues, ensure_ascii=False),
            auto_like=auto_like,
        )
        if will_auto_like:
            summary.auto_likes_count += 1

    return summary


def import_configured_xml(db: TrackDB, cfg: Config) -> RekordboxImportSummary | None:
    """Importiert die in rekordbox.import_xml_path konfigurierte Rückkanal-XML.

    Liest cfg.raw["rekordbox"] defensiv (fehlender Abschnitt oder Schlüssel -> kein Fehler).
    import_xml_path leer/fehlt/kein str -> None ohne Log-Meldung (Feature aus). Datei existiert
    nicht -> log.warning mit dem Pfad und None: der Laptop hat evtl. noch nicht synchronisiert.
    Sonst import_rekordbox_xml mit rekordbox.path_map (fehlt/kein dict -> {}) und auto_like=True.
    Die Map geht unverändert wie beim Export hinein; das Umkehren Laptop->Server erledigt
    parse_rekordbox_xml. Lese-/Parse-Fehler werden nicht geschluckt, damit der Aufrufer sie
    sichtbar machen kann (Goldene Regel 7). Schreibt nur in die TrackDB.
    """
    rb_cfg = cfg.raw.get("rekordbox")
    if not isinstance(rb_cfg, dict):
        return None
    xml_path_str = rb_cfg.get("import_xml_path")
    if not isinstance(xml_path_str, str) or not xml_path_str.strip():
        return None

    xml_path = Path(xml_path_str.strip())
    if not xml_path.is_file():
        log.warning("Rekordbox-Rückkanal: %s nicht gefunden – Import übersprungen", xml_path)
        return None

    path_map = rb_cfg.get("path_map")
    if not isinstance(path_map, dict):
        path_map = {}

    match_by_name = rb_cfg.get("import_match_by_name") is not False

    summary = import_rekordbox_xml(
        db, xml_path, path_map, auto_like=True, match_by_name=match_by_name
    )
    log.info(
        "Rekordbox-Rückkanal: %d Tracks in der XML, %d zugeordnet, %d nicht gefunden",
        summary.total_tracks, summary.matched, summary.unmatched,
    )
    return summary

