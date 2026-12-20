"""Datenmodelle, Enums und Konstanten für die Track-Datenbank."""
from __future__ import annotations

import dataclasses
import json
import posixpath
import sqlite3
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any

STALE_TIMEOUT_MINUTES: dict[str, int] = {"embedding": 120, "caption": 30, "tag_backfill": 30, "fingerprint": 30}


class TrackStatus(str, Enum):
    ARCHIVE = "archive"    # Bestehende Master-Sammlung (/music/Schranz)
    INBOX = "inbox"        # Neu heruntergeladene, geprüfte Tracks
    REJECTED = "rejected"  # Abgelehnte Fakes / Brickwall-Clipped


class QualityStatus(str, Enum):
    OK = "ok"                          # Bitrate und Spektrum einwandfrei
    FAKE_TRANSCODE = "fake_transcode"  # Spektrums-Cutoff zu niedrig (z.B. 128k in 320k Container)
    CLIPPED = "clipped"                # Brickwall-Mastering / Dynamikbereich zu gering
    CORRUPT = "corrupt"                # ffprobe / Audio-Parsing fehlgeschlagen
    UNKNOWN = "unknown"                # Noch nicht geprüft


class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class JobType(str, Enum):
    EMBEDDING = "embedding"        # Asynchrones Audio-Embedding (Workstation)
    CAPTION = "caption"            # Audio-Beschreibung / KI-Zusammenfassung
    TAG_BACKFILL = "tag_backfill"  # Opt-in Metadaten-Ergänzung
    FINGERPRINT = "fingerprint"    # Chromaprint-Berechnung
    CUES = "cues"                  # Cue- und Strukturanalyse (GPU-Workstation)


def _normalize_path(p: str | Path) -> str:
    """Reine Zeichenkettenoperation, kein Dateisystemzugriff:
    posixpath.normpath(str(p).replace("\\", "/")).
    Löst "." und ".." auf, doppelte und abschließende "/" verschwinden, Backslashes werden "/".
    Relative Pfade bleiben relativ (bewusst kein abspath: das Ergebnis hinge vom
    Arbeitsverzeichnis ab), Symlinks werden nicht aufgelöst (NFS).
    """
    return posixpath.normpath(str(p).replace("\\", "/"))


@dataclass
class TrackRecord:
    path: str
    mtime: float
    size: int
    id: int | None = None
    format: str | None = None
    bitrate_kbps: float | None = None
    cutoff_hz: int | None = None
    # Default None, damit beim INSERT der SQLite-DEFAULT ('unknown' / 'archive') greift
    # und beim UPDATE bestehende Werte nicht überschrieben werden.
    quality_status: QualityStatus | str | None = None
    quality_details: dict[str, Any] | None = None
    bpm: float | None = None
    bpm_source: str | None = None  # 'audio', 'tag', 'text', 'manual'
    key_camelot: str | None = None
    key_name: str | None = None
    bpm_confidence: float | None = None  # 0..1 aus analysis.analyze_track, None = unbekannt
    key_confidence: float | None = None  # Mode-Konfidenz 0..1, None = unbekannt
    key_margin: float | None = None      # Marge zum zweitbesten Key, None = unbekannt
    lufs: float | None = None
    true_peak_dbfs: float | None = None
    loudness_range_lu: float | None = None
    artist: str | None = None
    title: str | None = None
    source_url: str | None = None
    # SoundCloud-ID; bei Inbox-Dateien aus dem Präfix [<id>], bei übernommenen
    # Sammlungsdateien per Fingerprint übertragen (ROADMAP 3.12).
    sc_id: int | None = None
    fingerprint: str | None = None
    fingerprint_duration: float | None = None
    status: TrackStatus | str | None = None
    feedback: str | None = None  # 'like', 'dislike', 'later'
    adopted_at: str | None = None  # Zeitstempel der Übernahme in die Sammlung (Format: YYYY-MM-DD HH:MM:SS)
    breakdown_ratio: float | None = None
    # Rekordbox-Import (nur lesend aus dem XML-Export, siehe sc_digger.rekordbox):
    rb_rating: int | None = None      # 0..5 Sterne (berechnet aus Rekordbox Rating 0..255)
    rb_play_count: int | None = None  # Abspielzähler aus PlayCount
    rb_bpm: float | None = None       # Rekordbox AverageBpm
    rb_key: str | None = None         # Rekordbox Tonality
    rb_cues: str | None = None        # JSON-String der Cue-Liste
    energy: int | None = None         # 1..5 Energie-Level (berechnet, siehe sc_digger.style)
    duration: float | None = None     # Länge der Datei in Sekunden (ffprobe)
    spectral_centroid_hz: float | None = None  # Helligkeit: mittlerer spektraler Schwerpunkt in Hz (librosa)
    created_at: str | None = None
    updated_at: str | None = None

    def __post_init__(self) -> None:
        self.path = _normalize_path(self.path)

    def to_db_dict(self) -> dict[str, Any]:
        """Konvertiert das Datenmodell in serialisierbare SQL-Werte."""
        data = asdict(self)
        if isinstance(self.quality_status, Enum):
            data["quality_status"] = self.quality_status.value
        if isinstance(self.status, Enum):
            data["status"] = self.status.value
        if self.quality_details is not None:
            data["quality_details"] = json.dumps(self.quality_details, ensure_ascii=False)
        return data

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> TrackRecord:
        """Erzeugt ein TrackRecord aus einer SQLite-Ergebniszeile.

        Resistent gegen unbekannte Spalten (z. B. nach Schema-Rollbacks).
        """
        d = dict(row)
        q_det = d.get("quality_details")
        if q_det and isinstance(q_det, str):
            try:
                d["quality_details"] = json.loads(q_det)
            except Exception:
                d["quality_details"] = None
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class JobRecord:
    track_id: int
    job_type: JobType | str
    id: int | None = None
    status: JobStatus | str = JobStatus.PENDING
    payload: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    attempts: int = 0
    created_at: str | None = None
    updated_at: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> JobRecord:
        """Erzeugt ein JobRecord aus einer SQLite-Ergebniszeile.

        Resistent gegen unbekannte Spalten.
        """
        d = dict(row)
        if "attempts" in d and d["attempts"] is None:
            d["attempts"] = 0
        payload = d.get("payload")
        if payload and isinstance(payload, str):
            try:
                d["payload"] = json.loads(payload)
            except Exception:
                d["payload"] = None
        result = d.get("result")
        if result and isinstance(result, str):
            try:
                d["result"] = json.loads(result)
            except Exception:
                d["result"] = None
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass(frozen=True)
class ArtistReputation:
    artist: str
    downloads: int = 0  # Tracks in inbox/archive ohne explizites Feedback
    likes: int = 0      # Tracks oder Store-Items mit feedback = 'like'
    dislikes: int = 0   # Tracks oder Store-Items mit feedback = 'dislike'
    stars: int = 0      # Summe der Rekordbox-Sterne (rb_rating 1..5) aller bewerteten Tracks


FEEDBACK_VALUES: tuple[str, ...] = ("like", "dislike", "later")


# Profil, zu dem Zeilen ohne ausdrückliche Angabe gehören. Muss zum DEFAULT der Spalten
# ``profile_id`` aus Migration 0020 passen, sonst fänden Bestandsdaten ihr Profil nicht.
DEFAULT_PROFILE = "schranz"

# Verlauf (Issue #596): Herkunft eines Eintrags und wie lange er aufgehoben wird.
ACTIVITY_SOURCES = ("web", "bot", "lauf")
ACTIVITY_KEEP_DAYS = 90


@dataclass(frozen=True)
class ActivityEntry:
    id: int
    at: str
    source: str
    action: str
    sc_id: int | None
    detail: str | None


def log_activity(conn: sqlite3.Connection, source: str, action: str, *,
                 sc_id: int | None = None, detail: str | None = None) -> bool:
    """Schreibt einen Verlaufseintrag über eine offene Verbindung, ohne zu committen.

    Löscht dabei Einträge, die älter als ACTIVITY_KEEP_DAYS sind. False bei unbekannter
    Herkunft, leerer Aktion, fehlender Tabelle (Datenbank noch nicht migriert) oder
    SQLite-Fehler. Wirft nie: Der Verlauf darf das eigentliche Speichern nicht verhindern.
    """
    if source not in ACTIVITY_SOURCES or not isinstance(action, str) or not action:
        return False
    try:
        conn.execute(
            "INSERT INTO activity_log (source, action, sc_id, detail) VALUES (?, ?, ?, ?)",
            (source, action, None if sc_id is None else int(sc_id), detail),
        )
        conn.execute(
            "DELETE FROM activity_log WHERE at < datetime('now', ?)",
            (f"-{ACTIVITY_KEEP_DAYS} days",),
        )
    except (sqlite3.Error, TypeError, ValueError):
        return False
    return True


# Erlaubte Werte in ``match_overrides.override_type``: die Handkorrektur ersetzt den
# Namens-Abgleich, deshalb bleiben es genau diese zwei Richtungen.
MATCH_OVERRIDE_TYPES = ("already_in_collection", "not_duplicate")
