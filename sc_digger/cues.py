"""Cue-Tags in Audiodateien: First-Kick, Drop und Breakdown lesen und schreiben.

Der Tag `SCDIGGER_FIRST_KICK` liegt in der Datei (Sekunden) und wird vom Rekordbox-XML-Export
als Memory Cue übernommen. Ablage wie die Lautheits-Tags in organize.py: MP3/WAV/AIFF als
ID3-TXXX-Frame mit desc = Tagname, FLAC als Vorbis-Kommentar, M4A als Freeform. Audio bleibt
unangetastet (Goldene Regel 4). Dazu kommen `SCDIGGER_DROP` (Drop-Zeitpunkt),
`SCDIGGER_DROP2` (zweiter Drop), `SCDIGGER_BREAKDOWN` (Beginn des Breakdowns) und
`SCDIGGER_BREAKDOWN_KIND` (`silence` oder `groove`); write_stem_cues schreibt die primären
Cues aus einem StemAnalysisResult.
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from sc_digger import phrase
from sc_digger.db import TrackDB, TrackRecord
from sc_digger.stems import StemAnalysisResult

log = logging.getLogger(__name__)

FIRST_KICK_TAG = "SCDIGGER_FIRST_KICK"
DROP_TAG = "SCDIGGER_DROP"
DROP2_TAG = "SCDIGGER_DROP2"
BREAKDOWN_TAG = "SCDIGGER_BREAKDOWN"
BREAKDOWN_KIND_TAG = "SCDIGGER_BREAKDOWN_KIND"
OUTRO_TAG = "SCDIGGER_OUTRO"

_ID3_EXTS = (".mp3", ".wav", ".aif", ".aiff")


def _valid_seconds(seconds: float) -> bool:
    """True, wenn seconds eine endliche Zahl >= 0 ist."""
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        return False
    return math.isfinite(val) and val >= 0


def _m4a_freeform_key(tag: str) -> str:
    """Freeform-Schlüssel eines M4A-Tags im iTunes-Namensraum."""
    return f"----:com.apple.iTunes:{tag}"


def write_string_tags(path: Path, values: Mapping[str, str]) -> bool:
    """Schreibt mehrere String-Tags in einem einzigen Mutagen-Öffnen/Speichern-Zyklus.

    True bei Erfolg (oder wenn values leer ist und die Datei existiert), False bei nicht
    existierender Datei, unbekanntem Format oder jedem Schreibfehler. Wirft nie.
    """
    path = Path(path)
    if not values:
        return path.is_file()
    try:
        if not path.is_file():
            log.warning("Datei existiert nicht für Tags %s: %s", ", ".join(values), path)
            return False

        try:
            import mutagen  # noqa: F401
        except ImportError:
            log.warning("mutagen nicht installiert – Tags übersprungen")
            return False

        ext = path.suffix.lower()

        if ext in _ID3_EXTS:
            from mutagen.id3 import TXXX
            if ext == ".mp3":
                from mutagen.id3 import ID3, ID3NoHeaderError
                try:
                    tags = ID3(str(path))
                except ID3NoHeaderError:
                    tags = ID3()
            elif ext == ".wav":
                from mutagen.wave import WAVE
                audio = WAVE(str(path))
                if audio.tags is None:
                    audio.add_tags()
                tags = audio.tags
            else:
                from mutagen.aiff import AIFF
                audio = AIFF(str(path))
                if audio.tags is None:
                    audio.add_tags()
                tags = audio.tags

            for tag, value in values.items():
                tags.delall(f"TXXX:{tag}")
                tags.add(TXXX(encoding=3, desc=tag, text=[value]))
            tags.save(str(path))
            return True

        if ext == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(str(path))
            for tag, value in values.items():
                audio[tag] = value
            audio.save()
            return True

        if ext == ".m4a":
            from mutagen.mp4 import MP4
            audio = MP4(str(path))
            if audio.tags is None:
                audio.add_tags()
            for tag, value in values.items():
                key = _m4a_freeform_key(tag)
                if key in audio.tags:
                    del audio.tags[key]
                audio[key] = [value.encode("utf-8")]
            audio.save()
            return True

        log.warning("Unbekanntes Format für Tags %s: %s", ", ".join(values), path)
        return False

    except Exception as e:
        log.warning("Tags %s schreiben fehlgeschlagen für %s: %s", ", ".join(values), path, e)
        return False


def _write_string_tag(path: Path, tag: str, value: str) -> bool:
    """Schreibt value in den Tag tag im formatspezifischen Ablageort. True bei Erfolg.

    Ablage wie die Lautheits-Tags in organize.py: MP3/WAV/AIFF als ID3-TXXX-Frame mit
    desc = tag, FLAC als Vorbis-Kommentar, M4A als Freeform. False (kein Fehler) bei nicht
    existierender Datei, unbekanntem Format und jedem Schreibfehler. Wirft nie.
    """
    return write_string_tags(path, {tag: value})


def extract_string_tags(audio: Any, ext: str, tags: Sequence[str]) -> dict[str, str | None]:
    """Liest mehrere String-Tags aus einem bereits geöffneten Mutagen-Objekt (wirft nie)."""
    out: dict[str, str | None] = {tag: None for tag in tags}
    if audio is None or not tags:
        return out
    try:
        ext = ext.lower()
        if ext in _ID3_EXTS:
            id3_tags = getattr(audio, "tags", audio)
            if id3_tags is None:
                return out
            for tag in tags:
                frame = id3_tags.get(f"TXXX:{tag}")
                if frame is not None and getattr(frame, "text", None):
                    out[tag] = str(frame.text[0])
        elif ext == ".flac":
            for tag in tags:
                vals = audio.get(tag)
                if vals:
                    out[tag] = str(vals[0])
        elif ext == ".m4a":
            for tag in tags:
                vals = audio.get(_m4a_freeform_key(tag))
                if vals:
                    first = vals[0]
                    if isinstance(first, bytes):
                        try:
                            out[tag] = first.decode("utf-8")
                        except UnicodeDecodeError:
                            continue
                    else:
                        out[tag] = str(first)
    except Exception:
        return out
    return out


def read_string_tags(path: Path, tags: Sequence[str]) -> dict[str, str | None]:
    """Liest mehrere String-Tags in einem einzigen Mutagen-Dateizugriff (wirft nie)."""
    out: dict[str, str | None] = {tag: None for tag in tags}
    if not tags:
        return out
    path = Path(path)
    try:
        if not path.is_file():
            return out

        try:
            import mutagen
        except ImportError:
            return out

        ext = path.suffix.lower()
        audio: Any = None
        if ext == ".mp3":
            from mutagen.id3 import ID3
            audio = ID3(str(path))
        elif ext in (".wav", ".aif", ".aiff"):
            audio = mutagen.File(str(path))
        elif ext == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(str(path))
        elif ext == ".m4a":
            from mutagen.mp4 import MP4
            audio = MP4(str(path))
        else:
            return out

        return extract_string_tags(audio, ext, tags)
    except Exception:
        return out


def _read_string_tag(path: Path, tag: str) -> str | None:
    """Liest den Tag tag als Rohstring. None, wenn er fehlt, die Datei nicht lesbar ist oder
    das Format keine Tags kennt. Wirft nie.
    """
    return read_string_tags(path, (tag,)).get(tag)


def _parse_seconds(raw: str | None) -> float | None:
    """Rohstring als endliche Sekundenzahl >= 0, sonst None."""
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return val


def write_first_kick_tag(path: Path, seconds: float) -> bool:
    """Schreibt seconds als f"{seconds:.3f}" in den Tag FIRST_KICK_TAG, ersetzt einen vorhandenen
    Wert (kein Doppel). True bei Erfolg. False (kein Fehler) bei nicht existierender Datei,
    unbekanntem Format, seconds < 0, NaN oder inf und bei jedem Schreibfehler. Wirft nie.
    """
    path = Path(path)
    if not path.is_file():
        log.warning("Datei existiert nicht für First-Kick-Tag: %s", path)
        return False
    if not _valid_seconds(seconds):
        log.warning("Ungültiger First-Kick-Wert für %s: %r", path, seconds)
        return False
    return _write_string_tag(path, FIRST_KICK_TAG, f"{float(seconds):.3f}")


def read_first_kick_tag(path: Path) -> float | None:
    """Liest den Tag und gibt Sekunden zurück. None, wenn er fehlt, kein endlicher Wert >= 0 ist,
    die Datei nicht lesbar ist oder das Format keine Tags kennt. Wirft nie.
    """
    return _parse_seconds(_read_string_tag(Path(path), FIRST_KICK_TAG))


def write_drop_tag(path: Path, seconds: float) -> bool:
    """Schreibt seconds als f"{seconds:.3f}" in den Tag DROP_TAG, ersetzt einen vorhandenen Wert
    (kein Doppel). True bei Erfolg. False (kein Fehler) bei nicht existierender Datei,
    unbekanntem Format, seconds < 0, NaN oder inf und bei jedem Schreibfehler. Wirft nie.
    """
    path = Path(path)
    if not path.is_file():
        log.warning("Datei existiert nicht für Drop-Tag: %s", path)
        return False
    if not _valid_seconds(seconds):
        log.warning("Ungültiger Drop-Wert für %s: %r", path, seconds)
        return False
    return _write_string_tag(path, DROP_TAG, f"{float(seconds):.3f}")


def read_drop_tag(path: Path) -> float | None:
    """Liest DROP_TAG als Sekunden. None, wenn er fehlt oder kein endlicher Wert >= 0 ist.
    Wirft nie.
    """
    return _parse_seconds(_read_string_tag(Path(path), DROP_TAG))


def write_drop2_tag(path: Path, seconds: float) -> bool:
    """Schreibt seconds als f"{seconds:.3f}" in den Tag DROP2_TAG, ersetzt einen vorhandenen Wert
    (kein Doppel). True bei Erfolg. False (kein Fehler) bei nicht existierender Datei,
    unbekanntem Format, seconds < 0, NaN oder inf und bei jedem Schreibfehler. Wirft nie.
    """
    path = Path(path)
    if not path.is_file():
        log.warning("Datei existiert nicht für Drop2-Tag: %s", path)
        return False
    if not _valid_seconds(seconds):
        log.warning("Ungültiger Drop2-Wert für %s: %r", path, seconds)
        return False
    return _write_string_tag(path, DROP2_TAG, f"{float(seconds):.3f}")


def read_drop2_tag(path: Path) -> float | None:
    """Liest DROP2_TAG (Zweiter Drop) als Sekunden. None, wenn er fehlt oder kein endlicher
    Wert >= 0 ist. Wirft nie.
    """
    return _parse_seconds(_read_string_tag(Path(path), DROP2_TAG))


def write_outro_tag(path: Path, seconds: float) -> bool:
    """Schreibt seconds als f"{seconds:.3f}" in den Tag OUTRO_TAG, ersetzt einen vorhandenen Wert
    (kein Doppel). True bei Erfolg. False (kein Fehler) bei nicht existierender Datei,
    unbekanntem Format, seconds < 0, NaN oder inf und bei jedem Schreibfehler. Wirft nie.
    """
    path = Path(path)
    if not path.is_file():
        log.warning("Datei existiert nicht für Outro-Tag: %s", path)
        return False
    if not _valid_seconds(seconds):
        log.warning("Ungültiger Outro-Wert für %s: %r", path, seconds)
        return False
    return _write_string_tag(path, OUTRO_TAG, f"{float(seconds):.3f}")


def read_outro_tag(path: Path) -> float | None:
    """Liest OUTRO_TAG als Sekunden. None, wenn er fehlt oder kein endlicher Wert >= 0 ist.
    Wirft nie.
    """
    return _parse_seconds(_read_string_tag(Path(path), OUTRO_TAG))


def write_breakdown_tag(path: Path, seconds: float, kind: str | None = None) -> bool:
    """Schreibt SCDIGGER_BREAKDOWN (seconds als f"{seconds:.3f}") und, wenn kind nicht None ist,
    SCDIGGER_BREAKDOWN_KIND ("silence" oder "groove"). True, wenn der Sekunden-Tag und ein
    angegebener kind-Tag geschrieben wurden. False (kein Fehler) bei nicht existierender Datei,
    unbekanntem Format, ungültigen Sekunden und jedem Schreibfehler. Wirft nie.
    """
    path = Path(path)
    if not path.is_file():
        log.warning("Datei existiert nicht für Breakdown-Tag: %s", path)
        return False
    if not _valid_seconds(seconds):
        log.warning("Ungültiger Breakdown-Wert für %s: %r", path, seconds)
        return False
    batch: dict[str, str] = {BREAKDOWN_TAG: f"{float(seconds):.3f}"}
    if kind is not None:
        batch[BREAKDOWN_KIND_TAG] = str(kind)
    return write_string_tags(path, batch)


def write_cue_tags(
    path: Path,
    *,
    first_kick_s: float | None = None,
    drop_s: float | None = None,
    drop2_s: float | None = None,
    breakdown_s: float | None = None,
    breakdown_kind: str | None = None,
    outro_s: float | None = None,
) -> bool:
    """Schreibt alle übergebenen Cue-Tags in einem einzigen Schreibvorgang.

    Ungültige Einzelwerte werden mit Warnung übersprungen (und markieren das Gesamtergebnis
    als False), gültige Werte derselben Gruppe werden dennoch geschrieben. True, wenn
    mindestens ein Tag geschrieben wurde und kein Schreib-/Validierungsfehler auftrat.
    Wirft nie.
    """
    path = Path(path)
    batch: dict[str, str] = {}
    all_valid = True

    def _add_sec(tag: str, label: str, val: float | None) -> bool:
        nonlocal all_valid
        if val is None:
            return False
        if not _valid_seconds(val):
            log.warning("Ungültiger %s-Wert für %s: %r", label, path, val)
            all_valid = False
            return False
        batch[tag] = f"{float(val):.3f}"
        return True

    _add_sec(FIRST_KICK_TAG, "First-Kick", first_kick_s)
    _add_sec(DROP_TAG, "Drop", drop_s)
    _add_sec(DROP2_TAG, "Drop2", drop2_s)
    if _add_sec(BREAKDOWN_TAG, "Breakdown", breakdown_s) and breakdown_kind is not None:
        batch[BREAKDOWN_KIND_TAG] = str(breakdown_kind)
    _add_sec(OUTRO_TAG, "Outro", outro_s)

    if not batch:
        return False
    return write_string_tags(path, batch) and all_valid


def read_breakdown_tag(path: Path) -> float | None:
    """Liest SCDIGGER_BREAKDOWN als Sekunden. None, wenn er fehlt oder kein endlicher Wert >= 0
    ist. Wirft nie.
    """
    return _parse_seconds(_read_string_tag(Path(path), BREAKDOWN_TAG))


def read_breakdown_kind_tag(path: Path) -> str | None:
    """Liest SCDIGGER_BREAKDOWN_KIND ("silence" oder "groove") oder None. Leere Werte und
    fehlende Tags ergeben None. Wirft nie.
    """
    raw = _read_string_tag(Path(path), BREAKDOWN_KIND_TAG)
    if raw is None:
        return None
    raw = raw.strip()
    return raw or None


def write_stem_cues(path: Path, result: StemAnalysisResult, *, bpm: float | None = None,
                    downbeats: Sequence[float] | None = None,
                    phrase_align: bool = False) -> bool:
    """Schreibt first_kick_s, den ersten Drop und den ersten Breakdown aus result in path.

    Nutzt write_first_kick_tag, write_drop_tag und write_breakdown_tag. Ist phrase_align=True,
    bpm > 0 und result.first_kick_s vorhanden, werden Drop und Breakdown vor dem Schreiben per
    phrase.quantize_to_phrase auf das 16/32-Beat-Phrasengitter ausgerichtet; der erste Kick
    bleibt unverändert. True, wenn alle tatsächlich geschriebenen Tags erfolgreich waren;
    False, wenn nichts zu schreiben war oder ein Schreibvorgang fehlschlägt. Wirft nie.
    """
    first_kick = result.first_kick_s
    drop_s: float | None = result.drops[0].start_s if result.drops else None
    breakdown = result.breakdowns[0] if result.breakdowns else None
    breakdown_s: float | None = breakdown.start_s if breakdown is not None else None

    if phrase_align and bpm is not None and bpm > 0 and first_kick is not None:
        if drop_s is not None:
            drop_s = phrase.quantize_to_phrase(drop_s, first_kick, bpm, downbeats=downbeats)
        if breakdown_s is not None:
            breakdown_s = phrase.quantize_to_phrase(breakdown_s, first_kick, bpm,
                                                    downbeats=downbeats)

    return write_cue_tags(
        path,
        first_kick_s=first_kick,
        drop_s=drop_s if result.drops else None,
        breakdown_s=breakdown_s if breakdown is not None else None,
        breakdown_kind=breakdown.kind if breakdown is not None else None,
    )


def _write_inbox_cues(path: Path, result: dict[str, Any], inbox_dir: Path | str | None) -> None:
    """Schreibt die Cue-Tags aus einem Worker-Ergebnis, aber nur für Dateien in der Inbox.

    Liegt die Datei in der Sammlung, bleibt sie unberührt (Goldene Regel 4). Die
    Schreibfunktionen selbst prüfen Werte und Datei und werfen nie.
    """
    if inbox_dir is None:
        return
    try:
        if not path.resolve().is_relative_to(Path(inbox_dir).resolve()):
            return
    except (OSError, RuntimeError, ValueError):
        return

    write_cue_tags(
        path,
        first_kick_s=result.get("first_kick_s"),
        drop_s=result.get("drop_s"),
        drop2_s=result.get("drop2_s"),
        breakdown_s=result.get("breakdown_s"),
        breakdown_kind=result.get("breakdown_kind"),
        outro_s=result.get("outro_s"),
    )


def apply_cue_result(
    db: TrackDB,
    job_id: int,
    result: dict[str, Any],
    *,
    inbox_dir: Path | str | None = None,
) -> bool:
    """Übernimmt das Ergebnis eines Cues-Jobs in die Track-DB und schreibt Inbox-Tags.

    1. Liest Job und zugehörigen Track. Fehlen diese: Rückgabe False.
    2. Speichert result.get('cues') (als JSON-String) in track.rb_cues sowie
       result.get('breakdown_ratio') in track.breakdown_ratio.
    3. Falls inbox_dir übergeben wurde und track.path innerhalb von inbox_dir liegt:
       Schreibt first_kick_s, drop_s, drop2_s, breakdown_s/kind per sc_digger.cues
       in die Datei. Liegt track.path außerhalb von inbox_dir (Archiv): Datei unberührt lassen.
    Gibt True bei Erfolg zurück, False bei Fehlern. Wirft nie.
    """
    if not isinstance(result, dict):
        log.warning("Cue-Ergebnis für Job %s ist kein Objekt (%s)", job_id, type(result).__name__)
        return False

    raw_cues = result.get("cues")
    cues_value = [
        entry
        for entry in (raw_cues if isinstance(raw_cues, list) else [])
        if isinstance(entry, dict)
        and isinstance(entry.get("time"), (int, float))
        and not isinstance(entry.get("time"), bool)
        and math.isfinite(entry["time"])
        and entry["time"] > 0.0
    ]
    if not cues_value:
        log.warning("Cue-Ergebnis für Job %s ohne verwertbare Cues, nicht übernommen", job_id)
        return False

    try:
        job = db.get_job_by_id(int(job_id))
        if job is None:
            log.warning("Cue-Job %s nicht gefunden", job_id)
            return False
        track = db.get_track_by_id(int(job.track_id))
        if track is None:
            log.warning("Track %s zu Cue-Job %s nicht gefunden", job.track_id, job_id)
            return False

        rb_cues = json.dumps(cues_value, ensure_ascii=False, allow_nan=False)
        breakdown_ratio = result.get("breakdown_ratio")
        if breakdown_ratio is not None:
            breakdown_ratio = float(breakdown_ratio)
            if not math.isfinite(breakdown_ratio):
                raise ValueError(f"Ungültiges breakdown_ratio: {breakdown_ratio!r}")

        db.upsert_track(TrackRecord(
            path=track.path,
            mtime=track.mtime,
            size=track.size,
            rb_cues=rb_cues,
            breakdown_ratio=breakdown_ratio,
        ))
    except Exception as e:
        log.warning("Cue-Ergebnis für Job %s nicht übernommen: %s", job_id, e)
        return False

    _write_inbox_cues(Path(track.path), result, inbox_dir)
    return True
