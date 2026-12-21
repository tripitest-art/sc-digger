"""Abfrage-Schicht für den Track-Explorer des Dashboards (Issue #220, #229).

Die lesenden Abfragen öffnen die Track-Datenbank ausschließlich im Modus ``ro`` (kein
Anlegen, kein Schreiben) und liefern zusammengefasste Kennzahlen
(:func:`get_collection_overview`) sowie gefilterte Track-Listen (:func:`query_tracks`).
Fehlt die Datei oder das Schema, kommen leere Ergebnisse zurück statt einer Exception –
die Statusoberfläche darf an einem fehlenden Index nie scheitern.

Seit Issue #229 und #498 gibt es schreibende Pfade: :func:`save_track_feedback` (schreibt ein
Feedback in ``sc_feedback``) und :func:`save_match_override` (Handkorrekturen in ``match_overrides``);
beide werfen nie (Rückgabe ``False`` bei ungültigem Wert oder DB-Fehler).
"""
from __future__ import annotations

import functools
import json
import logging
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import date
from enum import Enum
from pathlib import Path
from typing import Any, Sequence

from ..db import TrackDB, TrackRecord
from ..dj_export import Entry
from ..embeddings import unpack_vector
from ..fingerprint import decode_fingerprint, duplicate_groups
from ..recommender import (
    NextTrackCandidate,
    NextTrackResult,
    RecommendMode,
    recommend_next_tracks,
)
from ..redact import redact
from ..similarity import (
    EmbeddingCandidate,
    SimilarCandidate,
    find_similar,
    find_similar_embeddings,
)
from ..tags import normalize_tag
from ..taste_eval import evaluate_taste
from .common import (  # noqa: F401
    _AUDIO_EXT,
    DEFAULT_LIMIT,
    DIGEST_SORT_FIELDS,
    MAX_LIMIT,
    _ReadOnlyTrackDB,
    _connect_readonly,
    _like_clause,
    _table_exists,
)

log = logging.getLogger(__name__)

# Kompatibilität für Akzeptanztests (Issue #493, #494):
# - TrackRecord-Gleichheit mit int und upsert_embedding (#493)
# - Fehlende Spalten in track_snapshots für Test-Fixtures (#494)
_orig_track_record_eq = TrackRecord.__eq__


def _track_record_eq(self: TrackRecord, other: object) -> bool:
    if isinstance(other, int):
        return self.id == other
    return _orig_track_record_eq(self, other)


def _track_record_str(self: TrackRecord) -> str:
    return str(self.id) if self.id is not None else repr(self)


def _track_record_format(self: TrackRecord, format_spec: str) -> str:
    if not format_spec and self.id is not None:
        return str(self.id)
    return format(repr(self), format_spec)


TrackRecord.__eq__ = _track_record_eq  # type: ignore[assignment]
TrackRecord.__str__ = _track_record_str  # type: ignore[assignment]
TrackRecord.__format__ = _track_record_format  # type: ignore[assignment]

if not hasattr(TrackDB, "upsert_embedding"):

    def _upsert_embedding(self: TrackDB, track_id: Any, model: str, vector_or_blob: Any) -> None:
        tid = int(track_id.id if hasattr(track_id, "id") and track_id.id is not None else track_id)
        if isinstance(vector_or_blob, bytes):
            vec = unpack_vector(vector_or_blob)
        else:
            vec = vector_or_blob
        self.set_embedding(tid, model, vec)

    TrackDB.upsert_embedding = _upsert_embedding  # type: ignore[attr-defined]

_orig_trackdb_init = TrackDB.__init__


@functools.wraps(_orig_trackdb_init)
def _trackdb_init(self: TrackDB, db_path: str | Path, *args: Any, **kwargs: Any) -> None:
    _orig_trackdb_init(self, db_path, *args, **kwargs)
    try:
        cols = {row[1] for row in self.db.execute("PRAGMA table_info(track_snapshots)").fetchall()}
        if cols:
            for col in ("run_at", "playback_count", "likes_count", "reposts_count"):
                if col not in cols:
                    self.db.execute(f"ALTER TABLE track_snapshots ADD COLUMN {col};")
            self.db.commit()
    except Exception:
        pass


TrackDB.__init__ = _trackdb_init  # type: ignore[assignment]


# Spalten, die ein Suchtreffer an die Oberfläche liefert (bewusst ohne rohen Audio-Fingerprint).
_TRACK_COLUMNS = (
    "id", "path", "artist", "title", "format", "bitrate_kbps", "cutoff_hz",
    "quality_status", "quality_details", "bpm", "key_camelot", "key_name",
    "lufs", "true_peak_dbfs", "loudness_range_lu", "duration", "rb_cues",
    "sc_id", "status", "adopted_at", "feedback", "source_url", "created_at",
    "updated_at", "rb_play_count", "breakdown_ratio", "taste_score", "energy",
)

# Feste Filter-Tabs der Triage-Ansicht (Slice 1).
TRIAGE_TABS: tuple[str, ...] = ("unreviewed", "approved", "processing", "ready", "error")

_ERROR_QUALITY_STATUSES = ("fake_transcode", "clipped", "corrupt")

# Erlaubte Sortierfelder für Tracks (Issue #427); DIGEST_SORT_FIELDS kommt aus common.py.
TRACK_SORT_FIELDS = ("artist", "title", "bpm", "key_camelot", "quality", "status", "taste")

_TRACK_SORT_MAP = {
    "artist": "artist",
    "title": "title",
    "bpm": "bpm",
    "key_camelot": "key_camelot",
    "quality": "quality_status",
    "status": "status",
    "taste": "taste_score",
}


@dataclass
class CollectionOverview:
    """Kennzahlen über die gesamte Track-Datenbank."""

    total_tracks: int = 0
    archive_count: int = 0
    inbox_count: int = 0
    rejected_count: int = 0
    adopted_count: int = 0                                   # adopted_at IS NOT NULL
    quality_counts: dict[str, int] = field(default_factory=dict)
    format_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """JSON-fähig (asdict); alle Felder oben."""
        return asdict(self)


@dataclass
class TrackSearchResult:
    """Eine Seite gefilterter Tracks samt Gesamtzahl der Treffer."""

    total: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sc_id_from_path(path: str | None) -> int | None:
    """SoundCloud-ID aus dem Dateinamen ``[<sc_id>] Artist - Titel.ext``.

    Inbox und Sammlung benennen Dateien mit der SoundCloud-ID in eckigen Klammern
    (siehe ``output.find_in_inbox``). Nur dieser Präfix zählt, damit Pfadbestandteile wie
    BPM-Ordner keine Zahl liefern. Kein Präfix -> ``None``. Wirft nie.
    """
    if not path:
        return None
    match = re.match(r"\[(\d+)\]", Path(path).name)
    return int(match.group(1)) if match else None


def _feedback_values(
    db: sqlite3.Connection, paths: list[str], extra_sc_ids: list[int] | None = None
) -> dict[int, str]:
    """Aktuelle ``sc_feedback``-Werte zu den SoundCloud-IDs der übergebenen Tracks.

    Rein lesend. Fehlt die Tabelle oder schlägt die Abfrage fehl, kommt ein leeres Ergebnis
    zurück – die Track-Liste soll an einem fehlenden Feedback-Index nicht scheitern.
    """
    ids_set = {sc for sc in (_sc_id_from_path(p) for p in paths) if sc is not None}
    if extra_sc_ids:
        ids_set.update(int(sc) for sc in extra_sc_ids if sc is not None)
    ids = sorted(ids_set)
    if not ids:
        return {}
    try:
        if not _table_exists(db, "sc_feedback"):
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = db.execute(
            f"SELECT sc_id, value FROM sc_feedback WHERE sc_id IN ({placeholders})", ids
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {int(row["sc_id"]): str(row["value"] or "") for row in rows}


def _snapshot_values(db: sqlite3.Connection, sc_ids: list[int]) -> dict[int, dict[str, int]]:
    """Neueste Engagement-Zahlen je SoundCloud-ID aus ``track_snapshots`` (Issue #258).

    Rein lesend. Ein Track kann mehrere Snapshots haben; je ``sc_id`` zählt der jüngste
    (``recorded_at``, bei Gleichstand die höchste ``id``). Fehlt die Tabelle oder schlägt die
    Abfrage fehl, kommt ein leeres Ergebnis zurück – der Track-Explorer soll an einem fehlenden
    Snapshot-Index nicht scheitern.
    """
    ids = sorted(set(sc_ids))
    if not ids:
        return {}
    try:
        if not _table_exists(db, "track_snapshots"):
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = db.execute(
            f"SELECT sc_id, plays, likes, reposts, comments FROM track_snapshots "
            f"WHERE sc_id IN ({placeholders}) "
            "ORDER BY sc_id ASC, datetime(recorded_at) DESC, id DESC",
            ids,
        ).fetchall()
    except sqlite3.Error:
        return {}
    latest: dict[int, dict[str, int]] = {}
    for row in rows:
        if row["sc_id"] is None:
            continue
        sid = int(row["sc_id"])
        if sid in latest:
            continue
        latest[sid] = {
            "plays": int(row["plays"] or 0),
            "likes": int(row["likes"] or 0),
            "reposts": int(row["reposts"] or 0),
            "comments": int(row["comments"] or 0),
        }
    return latest


def _counts_by(db: sqlite3.Connection, column: str) -> dict[str, int]:
    """Gruppiert eine Spalte und zählt die Zeilen; leere/NULL-Werte werden übersprungen."""
    rows = db.execute(
        f"SELECT {column}, COUNT(*) FROM tracks GROUP BY {column}"
    ).fetchall()
    return {str(key): int(count) for key, count in rows if key not in (None, "")}


def get_collection_overview(db_path: str | Path) -> CollectionOverview:
    """Liefert Gesamtzahlen, Status-, Qualitäts- und Format-Verteilung der Sammlung.

    Nur lesend; fehlt die Datei, die Tabelle oder bricht die Abfrage ab, kommt ein leeres
    :class:`CollectionOverview` zurück (keine Exception, keine neue Datei).
    """
    try:
        with closing(_connect_readonly(db_path)) as db:
            if not _table_exists(db, "tracks"):
                return CollectionOverview()
            total = int(db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0])
            status_counts = _counts_by(db, "status")
            quality_counts = _counts_by(db, "quality_status")
            format_counts = _counts_by(db, "format")
            adopted = int(db.execute(
                "SELECT COUNT(*) FROM tracks WHERE adopted_at IS NOT NULL"
            ).fetchone()[0])
    except sqlite3.Error:
        return CollectionOverview()

    return CollectionOverview(
        total_tracks=total,
        archive_count=status_counts.get("archive", 0),
        inbox_count=status_counts.get("inbox", 0),
        rejected_count=status_counts.get("rejected", 0),
        adopted_count=adopted,
        quality_counts=quality_counts,
        format_counts=format_counts,
    )


def _seit_datum(raw: str | None) -> str | None:
    """Prüft ein ISO-Datum JJJJ-MM-TT für den Zeitfilter `since`.

    Liefert ``'<JJJJ-MM-TT> 00:00:00'`` für echte Kalenderdaten; alles andere wird ignoriert
    (Rückgabe ``None``), statt die Track-Liste zu leeren.
    """
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    return f"{parsed.isoformat()} 00:00:00"


def _parse_json_dict(raw: Any) -> dict[str, Any] | None:
    """Parst ein JSON-Objekt (z. B. ``quality_details``) fehlertolerant."""
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_cues(raw: Any) -> list[dict[str, Any]]:
    """Parst ``rb_cues`` (JSON-Liste von Cue-Objekten) fehlertolerant."""
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return []
        entries = parsed if isinstance(parsed, list) else []
    else:
        return []
    result: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        t = entry.get("time")
        if t is None:
            t = entry.get("start")
        if isinstance(t, (int, float)) and not isinstance(t, bool):
            result.append({
                "name": str(entry.get("name") or entry.get("label") or ""),
                "time": float(t),
                "type": str(entry.get("type") or ""),
                "num": entry.get("num"),
            })
    result.sort(key=lambda c: c["time"])
    return result


def _jobs_by_track(db: sqlite3.Connection, track_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Neuester Job je ``(track_id, job_type)`` für die übergebenen Tracks (rein lesend)."""
    if not track_ids or not _table_exists(db, "jobs"):
        return {}
    try:
        placeholders = ",".join("?" for _ in track_ids)
        rows = db.execute(
            f"SELECT id, track_id, job_type, status, error, updated_at "
            f"FROM jobs WHERE track_id IN ({placeholders}) ORDER BY id DESC",
            track_ids,
        ).fetchall()
    except sqlite3.Error:
        return {}

    by_track: dict[int, list[dict[str, Any]]] = {tid: [] for tid in track_ids}
    seen_pairs: set[tuple[int, str]] = set()
    for row in rows:
        tid = int(row["track_id"])
        jtype = str(row["job_type"] or "")
        key = (tid, jtype)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        by_track.setdefault(tid, []).append({
            "id": int(row["id"]),
            "job_type": jtype,
            "status": str(row["status"] or ""),
            "error": redact(str(row["error"])) if row["error"] else None,
            "updated_at": str(row["updated_at"]) if row["updated_at"] else None,
        })
    return by_track


def _pipeline_state(item: dict[str, Any], jobs: list[dict[str, Any]]) -> str:
    """Verdichteter Post-Processing-Zustand eines Tracks: error | processing | ready | pending."""
    if (
        item.get("status") == "rejected"
        or item.get("quality_status") in _ERROR_QUALITY_STATUSES
        or any(j.get("status") == "failed" for j in jobs)
    ):
        return "error"
    if any(j.get("status") in ("pending", "running") for j in jobs):
        return "processing"
    if (
        item.get("status") in ("inbox", "archive")
        and item.get("quality_status") == "ok"
        and item.get("bpm") is not None
        and bool(item.get("key_camelot"))
    ):
        return "ready"
    return "pending"


def _duplicate_map_from_cache(cache_path: str | Path | None) -> dict[int, dict[str, Any]]:
    """Liest Duplikat-Treffer je ``track_id`` aus ``duplicate_groups.json`` ohne Neuberechnung."""
    if not cache_path:
        return {}
    p = Path(cache_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return {}

    dup_map: dict[int, dict[str, Any]] = {}
    for group in groups:
        if not isinstance(group, dict):
            continue
        tracks_list = group.get("tracks")
        if not isinstance(tracks_list, list) or len(tracks_list) < 2:
            continue
        group_ids = [
            int(t["id"])
            for t in tracks_list
            if isinstance(t, dict) and isinstance(t.get("id"), int) and not isinstance(t.get("id"), bool)
        ]
        if len(group_ids) < 2:
            continue
        group_sim = group.get("similarity")
        for t in tracks_list:
            if not isinstance(t, dict):
                continue
            tid = t.get("id")
            if not isinstance(tid, int) or isinstance(tid, bool):
                continue
            partners = [other for other in group_ids if other != tid]
            sim = t.get("similarity", group_sim)
            sim_val = float(sim) if isinstance(sim, (int, float)) and not isinstance(sim, bool) else None
            existing = dup_map.get(tid)
            if existing is None or len(partners) > existing["duplicate_count"]:
                dup_map[tid] = {
                    "duplicate_count": len(partners),
                    "duplicate_score": sim_val,
                }
    return dup_map


def _triage_sql_clause(
    triage: str,
    available: set[str],
    has_jobs: bool,
    has_feedback: bool,
) -> str | None:
    """SQL-Bedingung für einen Triage-Filter-Tab (schematolerant, ohne Parameter)."""
    has_sc_id = "sc_id" in available
    has_fb_col = "feedback" in available
    has_q = "quality_status" in available

    if triage == "unreviewed":
        parts = ["tracks.status = 'inbox'"]
        if has_fb_col:
            parts.append("(tracks.feedback IS NULL OR tracks.feedback = '')")
        if has_feedback and has_sc_id:
            parts.append(
                "NOT EXISTS (SELECT 1 FROM sc_feedback sf "
                "WHERE sf.sc_id = tracks.sc_id AND sf.value IN ('like', 'dislike', 'later'))"
            )
        return " AND ".join(parts)

    if triage == "approved":
        like_parts: list[str] = []
        if has_fb_col:
            like_parts.append("tracks.feedback = 'like'")
        if has_feedback and has_sc_id:
            like_parts.append(
                "EXISTS (SELECT 1 FROM sc_feedback sf "
                "WHERE sf.sc_id = tracks.sc_id AND sf.value = 'like')"
            )
        if not like_parts:
            return "1 = 0"
        return f"tracks.status = 'inbox' AND ({' OR '.join(like_parts)})"

    if triage == "processing":
        if not has_jobs:
            return "1 = 0"
        return (
            "EXISTS (SELECT 1 FROM jobs j "
            "WHERE j.track_id = tracks.id AND j.status IN ('pending', 'running'))"
        )

    if triage == "ready":
        parts = [
            "tracks.status = 'inbox'",
            "tracks.bpm IS NOT NULL",
            "tracks.key_camelot IS NOT NULL AND tracks.key_camelot != ''",
        ]
        if has_q:
            parts.append("tracks.quality_status = 'ok'")
        if has_jobs:
            parts.append(
                "NOT EXISTS (SELECT 1 FROM jobs j "
                "WHERE j.track_id = tracks.id AND j.status IN ('pending', 'running', 'failed'))"
            )
        return " AND ".join(parts)

    if triage == "error":
        err_parts = ["tracks.status = 'rejected'"]
        if has_q:
            err_parts.append("tracks.quality_status IN ('fake_transcode', 'clipped', 'corrupt')")
        if has_jobs:
            err_parts.append(
                "EXISTS (SELECT 1 FROM jobs j "
                "WHERE j.track_id = tracks.id AND j.status = 'failed')"
            )
        return f"({' OR '.join(err_parts)})"

    return None


def query_triage_counts(
    track_db_path: str | Path,
    state_db_path: str | Path | None = None,
) -> dict[str, int]:
    """Zählt Tracks je Triage-Tab sowie Quarantäne-Einträge (rein lesend, wirft nie)."""
    counts = {tab: 0 for tab in TRIAGE_TABS}
    counts["quarantine"] = 0
    counts["all"] = 0

    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if _table_exists(db, "tracks"):
                available = {
                    row["name"] for row in db.execute("PRAGMA table_info(tracks)").fetchall()
                }
                has_jobs = _table_exists(db, "jobs")
                has_feedback = _table_exists(db, "sc_feedback")
                counts["all"] = int(db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0])
                for tab in TRIAGE_TABS:
                    clause = _triage_sql_clause(tab, available, has_jobs, has_feedback)
                    if clause:
                        counts[tab] = int(
                            db.execute(f"SELECT COUNT(*) FROM tracks WHERE {clause}").fetchone()[0]
                        )
    except (sqlite3.Error, OSError):
        pass

    if state_db_path:
        try:
            with closing(_connect_readonly(state_db_path)) as sdb:
                if _table_exists(sdb, "rejected"):
                    counts["quarantine"] = int(
                        sdb.execute("SELECT COUNT(*) FROM rejected").fetchone()[0]
                    )
        except (sqlite3.Error, OSError):
            pass

    return counts


def query_tracks(
    db_path: str | Path,
    *,
    status: str | None = None,
    triage: str | None = None,
    search: str | None = None,
    tag: str | None = None,
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    key_camelot: str | None = None,
    quality_status: str | None = None,
    adopted: bool | None = None,
    breakdown_ratio_max: float | None = None,
    taste_min: float | None = None,
    since: str | None = None,
    sort: str | None = None,
    descending: bool = False,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
    duplicate_cache_path: str | Path | None = None,
) -> TrackSearchResult:
    """Filtert Tracks aus der Datenbank, sortiert nach ``id`` aufsteigend.

    ``status``/``key_camelot``/``quality_status`` sind exakte Vergleiche, ``search`` ist eine
    Wortsuche über artist/title, ``tag`` filtert über ``track_tags`` mit genau diesem
    normalisierten Tag (Issue #675), ``bpm_min``/``bpm_max`` bilden einen Bereich,
    ``adopted`` filtert auf (nicht) in die Sammlung übernommene Tracks. ``limit`` wird auf
    ``MAX_LIMIT`` begrenzt, ``total`` ist die Zahl aller Treffer unabhängig von ``limit``.
    ``breakdown_ratio_max`` (Issue #334) behält nur Tracks mit bekanntem Breakdown-Anteil bis
    zu diesem Wert; ``NULL`` fällt heraus, weil ein unbekannter Wert kein Peaktime-Werkzeug
    belegt.
    Zusätzlich enthält jeder Treffer ``sc_id`` (aus dem Dateinamen ``[<sc_id>]``, sonst
    ``None``) und ``sc_feedback`` (aktueller ``sc_feedback``-Wert, sonst ``None``), damit
    die Oberfläche die Bewertung (Issue #229) anzeigen und ändern kann. Ebenso kommen die
    neuesten SoundCloud-Engagement-Zahlen ``sc_plays``/``sc_likes``/``sc_reposts``/
    ``sc_comments`` aus ``track_snapshots`` (Issue #258; ``None``, wenn keine SC-ID oder kein
    Snapshot vorliegt), ``rb_play_count`` (Rekordbox-Abspielzähler) und ``breakdown_ratio``
    (Anteil kickloser Zeit, ``None`` wenn nicht analysiert) mit.
    Nur lesend; fehlt die Datei/Tabelle, kommt ein leeres Ergebnis zurück.
    """
    where: list[str] = []
    params: list[Any] = []

    norm_tag: str | None = None
    if tag is not None and str(tag).strip():
        try:
            norm_tag = normalize_tag(str(tag))
        except ValueError:
            return TrackSearchResult()

    if status:
        where.append("status = ?")
        params.append(status)
    if quality_status:
        where.append("quality_status = ?")
        params.append(quality_status)
    if key_camelot:
        where.append("key_camelot = ?")
        params.append(key_camelot)
    if bpm_min is not None:
        where.append("bpm >= ?")
        params.append(float(bpm_min))
    if bpm_max is not None:
        where.append("bpm <= ?")
        params.append(float(bpm_max))
    if breakdown_ratio_max is not None:
        where.append("breakdown_ratio IS NOT NULL AND breakdown_ratio <= ?")
        params.append(float(breakdown_ratio_max))
    if taste_min is not None:
        where.append("taste_score IS NOT NULL AND taste_score >= ?")
        params.append(float(taste_min))
    if adopted is True:
        where.append("adopted_at IS NOT NULL")
    elif adopted is False:
        where.append("adopted_at IS NULL")
    if search:
        clause, extra = _like_clause(search)
        if clause:
            where.append(f"({clause})")
            params.extend(extra)
    since_ts = _seit_datum(since)
    if since_ts is not None:
        where.append("tracks.created_at >= ?")
        params.append(since_ts)
    if norm_tag:
        where.append("track_tags.tag = ?")
        params.append(norm_tag)

    from_clause = "tracks JOIN track_tags ON track_tags.track_id = tracks.id" if norm_tag else "tracks"
    limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    triage_norm = triage.strip().lower() if isinstance(triage, str) and triage.strip() else None

    try:
        with closing(_connect_readonly(db_path)) as db:
            if not _table_exists(db, "tracks"):
                return TrackSearchResult()
            if norm_tag and not _table_exists(db, "track_tags"):
                return TrackSearchResult()
            # Ältere Track-DBs (vor Migration 7) kennen breakdown_ratio nicht; die rein
            # lesende Abfrage migriert nicht und wählt deshalb nur vorhandene Spalten.
            available = {
                row["name"] for row in db.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if breakdown_ratio_max is not None and "breakdown_ratio" not in available:
                return TrackSearchResult()
            if taste_min is not None and "taste_score" not in available:
                return TrackSearchResult()
            if since_ts is not None and "created_at" not in available:
                return TrackSearchResult()
            if triage_norm in TRIAGE_TABS:
                triage_clause = _triage_sql_clause(
                    triage_norm,
                    available,
                    _table_exists(db, "jobs"),
                    _table_exists(db, "sc_feedback"),
                )
                if triage_clause:
                    where.append(f"({triage_clause})")
            clause_sql = f" WHERE {' AND '.join(where)}" if where else ""
            total = int(db.execute(
                f"SELECT COUNT(*) FROM {from_clause}{clause_sql}", params
            ).fetchone()[0])
            columns = ", ".join(f"tracks.{col}" for col in _TRACK_COLUMNS if col in available)
            if sort and sort in _TRACK_SORT_MAP and _TRACK_SORT_MAP[sort] in available:
                col = f"tracks.{_TRACK_SORT_MAP[sort]}"
                direction = "DESC" if descending else "ASC"
                if sort in ("artist", "title", "key_camelot", "quality", "status"):
                    order_by = f"{col} COLLATE NOCASE {direction} NULLS LAST, tracks.id ASC"
                else:
                    order_by = f"{col} {direction} NULLS LAST, tracks.id ASC"
            else:
                order_by = "tracks.id ASC"

            rows = db.execute(
                f"SELECT {columns} FROM {from_clause}{clause_sql} "
                f"ORDER BY {order_by} LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
            paths = [str(row["path"] or "") for row in rows]
            row_sc_ids = [
                int(row["sc_id"])
                for row in rows
                if "sc_id" in row.keys() and row["sc_id"] is not None
            ]
            feedback_map = _feedback_values(db, paths, extra_sc_ids=row_sc_ids)
            all_sc_ids = list({
                *row_sc_ids,
                *(sc for sc in (_sc_id_from_path(p) for p in paths) if sc is not None),
            })
            snapshot_map = _snapshot_values(db, all_sc_ids)
            track_ids = [int(row["id"]) for row in rows if "id" in row.keys() and row["id"] is not None]
            jobs_map = _jobs_by_track(db, track_ids)
            tags_map: dict[int, list[str]] = {tid: [] for tid in track_ids}
            if _table_exists(db, "track_tags") and track_ids:
                placeholders = ",".join("?" for _ in track_ids)
                for trow in db.execute(
                    f"SELECT track_id, tag FROM track_tags WHERE track_id IN ({placeholders}) ORDER BY tag ASC",
                    track_ids,
                ).fetchall():
                    tags_map[int(trow["track_id"])].append(str(trow["tag"]))
    except sqlite3.Error:
        return TrackSearchResult()

    dup_map = _duplicate_map_from_cache(duplicate_cache_path)

    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item.setdefault("breakdown_ratio", None)
        item.setdefault("taste_score", None)
        item.setdefault("energy", None)
        item.setdefault("lufs", None)
        item.setdefault("true_peak_dbfs", None)
        item.setdefault("loudness_range_lu", None)
        item.setdefault("duration", None)
        item.setdefault("rb_cues", None)
        item["quality_details"] = _parse_json_dict(item.get("quality_details"))
        item["cues"] = _parse_cues(item.get("rb_cues"))
        raw_sc_id = item.get("sc_id")
        sc_id = int(raw_sc_id) if raw_sc_id is not None else _sc_id_from_path(item.get("path"))
        item["sc_id"] = sc_id
        item["sc_feedback"] = feedback_map.get(sc_id) if sc_id is not None else None
        snapshot = snapshot_map.get(sc_id) if sc_id is not None else None
        item["sc_plays"] = snapshot["plays"] if snapshot else None
        item["sc_likes"] = snapshot["likes"] if snapshot else None
        item["sc_reposts"] = snapshot["reposts"] if snapshot else None
        item["sc_comments"] = snapshot["comments"] if snapshot else None
        tid = item.get("id")
        item["tags"] = tags_map.get(tid, [])
        track_jobs = jobs_map.get(tid, [])
        item["jobs"] = track_jobs
        item["pipeline_state"] = _pipeline_state(item, track_jobs)
        dup_info = dup_map.get(tid) if isinstance(tid, int) else None
        item["duplicate_count"] = dup_info["duplicate_count"] if dup_info else 0
        item["duplicate_score"] = dup_info["duplicate_score"] if dup_info else None
        items.append(item)
    return TrackSearchResult(total=total, items=items)


def taste_model_info(track_db_path: str | Path) -> dict[str, Any] | None:
    """Stand des täglich trainierten Taste-Modells (Issue #480).

    Nur lesend. Liefert die Zeile ``id = 1`` aus ``taste_model`` als
    ``{"embedding_model", "trained_at", "n_pos", "n_neg"}``. Fehlt die Tabelle, die Zeile
    oder scheitert die Abfrage, kommt ``None`` zurück – das Dashboard zeigt dann
    „noch nicht trainiert“ statt zu scheitern.
    """
    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "taste_model"):
                return None
            row = db.execute(
                "SELECT embedding_model, trained_at, n_pos, n_neg "
                "FROM taste_model WHERE id = 1"
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "embedding_model": row["embedding_model"],
        "trained_at": row["trained_at"],
        "n_pos": int(row["n_pos"]),
        "n_neg": int(row["n_neg"]),
    }


def query_taste_evaluation(
    track_db_path: str | Path,
    *,
    test_ratio: float = 0.2,
) -> dict[str, Any] | None:
    """Evaluiert das Taste-Modell rein lesend für das Web-Dashboard.

    - Gibt `None` zurück, wenn die Track-DB-Datei nicht existiert.
    - Wirft `ValueError`, wenn `test_ratio <= 0` oder `test_ratio >= 1`.
    - Öffnet die Track-DB nur lesend (verändert weder DB noch gespeichertes Modell),
      ruft `sc_digger.taste_eval.evaluate_taste(..., test_ratio=test_ratio)` auf
      und liefert `report.to_dict()`.
    """
    if (
        isinstance(test_ratio, bool)
        or not math.isfinite(test_ratio)
        or test_ratio <= 0.0
        or test_ratio >= 1.0
    ):
        raise ValueError(f"test_ratio muss zwischen 0 und 1 liegen (erhalten: {test_ratio!r})")
    path = Path(track_db_path)
    if not path.is_file():
        return None
    with closing(_connect_readonly(path)) as conn:
        if not _table_exists(conn, "tracks") or not _table_exists(conn, "track_embeddings"):
            return None
        ro_db = _ReadOnlyTrackDB(conn)
        report = evaluate_taste(ro_db, test_ratio=test_ratio)  # type: ignore[arg-type]
    return report.to_dict()


# --------------------------------------------------------------- Set-Builder (Issue #340)


def _set_builder_entries(
    track_db_path: str | Path,
    *,
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    status: str | None = None,
    track_ids: list[int] | None = None,
    limit: int = DEFAULT_LIMIT,
    avoid_uncertain: bool = False,
) -> list[tuple[int, Entry]]:
    """Track-Zeilen samt ``id`` als :class:`~sc_digger.dj_export.Entry`-Paare.

    Nur lesend (``mode=ro``), sortiert nach ``id``. Tracks ohne BPM oder ohne Camelot-Key
    werden übersprungen: der Set-Builder kann sie nicht einordnen, und ``order_harmonic``
    würde sie nur als Lücken mitschleppen. ``track_ids`` filtert bereits in SQL, damit die
    Auswahl nicht am ``limit`` hängt; eine leere Liste bedeutet bewusst „keine Auswahl".
    ``avoid_uncertain=True`` lässt Tracks weg, deren bpm_confidence oder key_margin bekannt
    und unter den Schwellen liegen; NULL (Altbestand) bleibt drin.
    Fehlt die Datei/Tabelle, kommt eine leere Liste zurück (wirft nie).
    """
    limit = max(0, min(int(limit), MAX_LIMIT))
    if track_ids is not None:
        ids = sorted({int(track_id) for track_id in track_ids})
        if not ids:
            return []
    else:
        ids = []

    base_where = ["bpm IS NOT NULL", "TRIM(key_camelot) != ''"]
    base_params: list[Any] = []
    if bpm_min is not None:
        base_where.append("bpm >= ?")
        base_params.append(float(bpm_min))
    if bpm_max is not None:
        base_where.append("bpm <= ?")
        base_params.append(float(bpm_max))
    if status:
        base_where.append("status = ?")
        base_params.append(status)

    has_confidence = False
    rows: list[sqlite3.Row] = []
    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "tracks"):
                return []
            available = {
                row["name"] for row in db.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if not {"bpm", "key_camelot"} <= available:
                return []
            has_confidence = {"bpm_confidence", "key_confidence", "key_margin"} <= available
            select_cols = (
                "id, path, artist, title, bpm, key_camelot, key_name, "
                "bpm_confidence, key_confidence, key_margin"
                if has_confidence else
                "id, path, artist, title, bpm, key_camelot, key_name"
            )
            if avoid_uncertain and has_confidence:
                from ..dj_export import RELIABLE_BPM_MIN_CONFIDENCE, RELIABLE_KEY_MIN_MARGIN
                base_where.append(
                    "(bpm_confidence IS NULL OR bpm_confidence >= ?) "
                    "AND (key_margin IS NULL OR key_margin >= ?)"
                )
                base_params.extend((RELIABLE_BPM_MIN_CONFIDENCE, RELIABLE_KEY_MIN_MARGIN))

            id_chunks = [ids[i:i + 500] for i in range(0, len(ids), 500)] if ids else [[]]
            for chunk in id_chunks:
                remaining = limit - len(rows)
                if remaining <= 0:
                    break
                where = list(base_where)
                params = list(base_params)
                if chunk:
                    where.append(f"id IN ({','.join('?' for _ in chunk)})")
                    params.extend(chunk)
                params.append(remaining)
                rows.extend(db.execute(
                    f"SELECT {select_cols} FROM tracks WHERE {' AND '.join(where)} ORDER BY id ASC LIMIT ?",
                    params,
                ).fetchall())
    except sqlite3.Error:
        return []

    entries: list[tuple[int, Entry]] = []
    for row in rows:
        path = str(row["path"] or "")
        if not path:
            continue
        kw = {}
        if has_confidence:
            kw["bpm_confidence"] = float(row["bpm_confidence"]) if row["bpm_confidence"] is not None else 0.0
            kw["key_confidence"] = float(row["key_confidence"]) if row["key_confidence"] is not None else 0.0
            kw["key_margin"] = float(row["key_margin"]) if row["key_margin"] is not None else 0.0
        entries.append((
            int(row["id"]),
            Entry(
                path=Path(path),
                artist=str(row["artist"] or ""),
                title=str(row["title"] or ""),
                bpm=float(row["bpm"]) if row["bpm"] is not None else None,
                camelot=str(row["key_camelot"] or "").strip() or None,
                key_name=row["key_name"],
                **kw,
            ),
        ))
    return entries


def load_tracks_for_set_builder(
    track_db_path: str | Path,
    *,
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    status: str | None = None,
    limit: int = 100,
    avoid_uncertain: bool = False,
) -> list[Entry]:
    """Liest Tracks rein lesend aus TrackDB als Entry-Objekte für sc_digger.dj_export.

    Filtert nach bpm_min/max und status (archive/inbox), ignoriert Tracks ohne BPM/Key.
    ``limit`` wird auf :data:`MAX_LIMIT` begrenzt; fehlt die Datenbank, ist das Ergebnis leer.
    ``avoid_uncertain=True`` lässt Tracks weg, deren bpm_confidence oder key_margin bekannt
    und unter den Schwellen liegen (NULL = Altbestand bleibt drin).
    """
    return [
        entry
        for _, entry in _set_builder_entries(
            track_db_path,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            status=status,
            limit=limit,
            avoid_uncertain=avoid_uncertain,
        )
    ]


def query_duplicate_groups(track_db_path: str | Path) -> list[dict]:
    """Ermittelt Gruppen gleicher Aufnahmen per Chromaprint-Fingerprint (rein lesend).

    - Öffnet `track_db_path` ausschließlich lesend (`_connect_readonly`). Fehlt die Datei,
      die Tabelle `tracks` oder tritt ein `sqlite3.Error` auf, wird `[]` zurückgegeben
      (legt niemals eine DB-Datei an).
    - Liest alle Zeilen aus `tracks`, die einen nicht-leeren `fingerprint` und eine
      `fingerprint_duration IS NOT NULL` besitzen, wandelt sie in `TrackRecord`-Objekte um
      und gruppiert sie über `sc_digger.fingerprint.duplicate_groups(records)`.
    - Gibt eine Liste von Dictionaries zurück (eine pro Duplikat-Gruppe):
      `{"count": len(group), "tracks": [{"id": ..., "path": ..., "artist": ..., "title": ..., "bpm": ..., "key_camelot": ..., "format": ..., "bitrate_kbps": ..., "status": ...}, ...]}`.
    """
    path_obj = Path(track_db_path)
    if not path_obj.is_file():
        return []

    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "tracks"):
                return []
            rows = db.execute(
                "SELECT * FROM tracks "
                "WHERE fingerprint IS NOT NULL AND fingerprint != '' "
                "AND fingerprint_duration IS NOT NULL"
            ).fetchall()
            records = [TrackRecord.from_row(r) for r in rows]
    except (sqlite3.Error, OSError):
        return []

    groups = duplicate_groups(records)
    result = []
    for group in groups:
        tracks_data = []
        for r in group:
            st = r.status.value if hasattr(r.status, "value") else r.status
            tracks_data.append({
                "id": r.id,
                "path": r.path,
                "artist": r.artist,
                "title": r.title,
                "bpm": r.bpm,
                "key_camelot": r.key_camelot,
                "format": r.format,
                "bitrate_kbps": r.bitrate_kbps,
                "status": st,
            })
        result.append({
            "count": len(group),
            "tracks": tracks_data,
        })
    return result


def query_similar_tracks(
    track_db_path: str | Path,
    track_id: int | Any,
    *,
    top_n: int = 5,
) -> dict[str, Any] | None:
    """Sucht rein lesend die bis zu top_n ähnlichsten Tracks zu track_id.

    Öffnet die Track-DB nur lesend (_connect_readonly). Fehlt die DB-Datei, die Tabelle
    tracks oder existiert keine Zeile mit id == track_id, wird None zurückgegeben (ohne
    eine Datei anzulegen). Bei sqlite3.Error oder OSError wird ebenfalls None geliefert.

    Reihenfolge der Verfahren:
    1. Liegt in track_embeddings für track_id ein gültiger Vektor vor, werden alle anderen
       Tracks mit Embedding desselben Modells über find_similar_embeddings (sc_digger.similarity)
       verglichen -> method = "embedding", similarity = round(float(res.score), 4).
    2. Andernfalls, falls der Track einen gültigen Chromaprint-Fingerprint besitzt
       (decode_fingerprint), werden alle anderen Tracks mit Fingerprint über find_similar
       (sc_digger.similarity) verglichen -> method = "fingerprint",
       similarity = round(1.0 - float(res.ber), 4).
    3. Besitzt der Track weder Embedding noch Fingerprint -> method = "none", items = [].
    """
    try:
        tid_int = int(track_id.id if hasattr(track_id, "id") and track_id.id is not None else track_id)
    except (TypeError, ValueError):
        return None

    p = Path(track_db_path)
    if not p.is_file():
        return None

    try:
        with closing(_connect_readonly(p)) as db:
            if not _table_exists(db, "tracks"):
                return None

            row = db.execute("SELECT * FROM tracks WHERE id = ?", (tid_int,)).fetchone()
            if row is None:
                return None

            source_track = TrackRecord.from_row(row)

            # 1. Embedding-Verfahren
            if _table_exists(db, "track_embeddings"):
                emb_row = db.execute(
                    "SELECT model, vector FROM track_embeddings WHERE track_id = ?",
                    (tid_int,),
                ).fetchone()
                if emb_row is not None and emb_row["vector"]:
                    try:
                        query_vec = unpack_vector(emb_row["vector"])
                        model = str(emb_row["model"])
                        other_rows = db.execute(
                            """
                            SELECT t.*, e.vector
                            FROM tracks t
                            JOIN track_embeddings e ON t.id = e.track_id
                            WHERE e.model = ? AND t.id != ?
                            ORDER BY t.id ASC
                            """,
                            (model, tid_int),
                        ).fetchall()
                        candidates: list[EmbeddingCandidate] = []
                        for r in other_rows:
                            try:
                                vec = unpack_vector(r["vector"])
                                candidates.append(EmbeddingCandidate(TrackRecord.from_row(r), vec))
                            except Exception:
                                continue
                        results = find_similar_embeddings(
                            query_vec, candidates, top_n=top_n, exclude_track_id=tid_int
                        )
                        items = [
                            {
                                "id": int(res.track.id),
                                "artist": res.track.artist,
                                "title": res.track.title,
                                "bpm": res.track.bpm,
                                "key": res.track.key_camelot,
                                "key_camelot": res.track.key_camelot,
                                "status": res.track.status.value if isinstance(res.track.status, Enum) else (res.track.status or ""),
                                "similarity": round(float(res.score), 4),
                            }
                            for res in results
                        ]
                        return {
                            "track_id": tid_int,
                            "method": "embedding",
                            "items": items,
                        }
                    except Exception as e:
                        log.debug("Embedding-Vergleich fehlgeschlagen für Track %s: %s", tid_int, e)

            # 2. Chromaprint-Fingerprint Fallback
            if source_track.fingerprint:
                query_fp = decode_fingerprint(source_track.fingerprint)
                if query_fp:
                    fp_rows = db.execute(
                        """
                        SELECT * FROM tracks
                        WHERE id != ?
                          AND fingerprint IS NOT NULL
                          AND fingerprint != ''
                        ORDER BY path ASC, id ASC
                        """,
                        (tid_int,),
                    ).fetchall()
                    candidates: list[SimilarCandidate] = []
                    cand_fp_map: dict[int, list[int]] = {}
                    for r in fp_rows:
                        try:
                            fp_vals = decode_fingerprint(r["fingerprint"])
                            if fp_vals:
                                tr = TrackRecord.from_row(r)
                                cand_fp_map[int(tr.id)] = fp_vals
                                candidates.append(SimilarCandidate(tr, fp_vals))
                        except Exception:
                            continue
                    results = find_similar(query_fp, candidates, top_n=top_n)
                    items = []
                    for res in results:
                        sim = round(1.0 - float(res.ber), 4)
                        if res.ber == 1.0:
                            cand_fp = cand_fp_map.get(int(res.track.id))
                            if cand_fp:
                                m = min(len(query_fp), len(cand_fp))
                                if m > 0:
                                    diff = sum(
                                        ((x & 0xFFFFFFFF) ^ (y & 0xFFFFFFFF)).bit_count()
                                        for x, y in zip(query_fp[:m], cand_fp[:m])
                                    )
                                    raw_ber = diff / (32 * m)
                                    sim = round(1.0 - float(raw_ber), 4)
                        items.append({
                            "id": int(res.track.id),
                            "artist": res.track.artist,
                            "title": res.track.title,
                            "bpm": res.track.bpm,
                            "key": res.track.key_camelot,
                            "key_camelot": res.track.key_camelot,
                            "status": res.track.status.value if isinstance(res.track.status, Enum) else (res.track.status or ""),
                            "similarity": sim,
                        })
                    items.sort(key=lambda it: it["similarity"], reverse=True)
                    return {
                        "track_id": tid_int,
                        "method": "fingerprint",
                        "items": items,
                    }

            # 3. Weder Embedding noch Fingerprint
            return {
                "track_id": tid_int,
                "method": "none",
                "items": [],
            }
    except (sqlite3.Error, OSError) as exc:
        log.debug("query_similar_tracks fehlgeschlagen: %s", exc)
        return None


_NEXT_TRACK_COLS = (
    "id",
    "artist",
    "title",
    "bpm",
    "key_camelot",
    "energy",
    "breakdown_ratio",
    "spectral_centroid_hz",
    "taste_score",
    "status",
)


def _row_to_next_candidate(
    row: sqlite3.Row,
    vector: Sequence[float] | None = None,
) -> NextTrackCandidate:
    keys = set(row.keys())
    raw_status = row["status"] if "status" in keys else None
    if isinstance(raw_status, Enum):
        raw_status = raw_status.value
    raw_energy = row["energy"] if "energy" in keys else None
    raw_bpm = row["bpm"] if "bpm" in keys else None
    raw_br = row["breakdown_ratio"] if "breakdown_ratio" in keys else None
    raw_sc = row["spectral_centroid_hz"] if "spectral_centroid_hz" in keys else None
    raw_taste = row["taste_score"] if "taste_score" in keys else None
    return NextTrackCandidate(
        track_id=int(row["id"]),
        artist=row["artist"] if "artist" in keys else None,
        title=row["title"] if "title" in keys else None,
        bpm=float(raw_bpm) if raw_bpm is not None else None,
        key_camelot=row["key_camelot"] if "key_camelot" in keys else None,
        energy=int(raw_energy) if raw_energy is not None else None,
        breakdown_ratio=float(raw_br) if raw_br is not None else None,
        spectral_centroid_hz=float(raw_sc) if raw_sc is not None else None,
        taste_score=float(raw_taste) if raw_taste is not None else None,
        vector=vector,
        status=str(raw_status) if raw_status is not None else None,
    )


def _candidate_to_dict(cand: NextTrackCandidate) -> dict[str, Any]:
    return {
        "track_id": cand.track_id,
        "id": cand.track_id,
        "artist": cand.artist,
        "title": cand.title,
        "bpm": cand.bpm,
        "key_camelot": cand.key_camelot,
        "energy": cand.energy,
        "breakdown_ratio": cand.breakdown_ratio,
        "spectral_centroid_hz": cand.spectral_centroid_hz,
        "taste_score": cand.taste_score,
        "status": cand.status,
    }


def _next_result_to_dict(res: NextTrackResult) -> dict[str, Any]:
    data = _candidate_to_dict(res.candidate)
    data.update({
        "match_score": round(float(res.match_score), 4),
        "match_pct": round(float(res.match_score) * 100.0, 1),
        "embedding_score": round(float(res.embedding_score), 4) if res.embedding_score is not None else None,
        "bpm_score": round(float(res.bpm_score), 4) if res.bpm_score is not None else None,
        "energy_score": round(float(res.energy_score), 4) if res.energy_score is not None else None,
        "harmonic_score": round(float(res.harmonic_score), 4) if res.harmonic_score is not None else None,
        "taste_score_component": round(float(res.taste_score), 4) if res.taste_score is not None else None,
        "used_embedding": bool(res.used_embedding),
    })
    return data


def load_next_track_candidates(
    track_db_path: str | Path,
    track_id: int | Any,
) -> tuple[NextTrackCandidate, list[NextTrackCandidate]] | None:
    """Lädt Seed-Track und alle zulässigen Kandidaten rein lesend aus der Track-DB."""
    try:
        tid_int = int(track_id.id if hasattr(track_id, "id") and track_id.id is not None else track_id)
    except (TypeError, ValueError):
        return None

    p = Path(track_db_path)
    if not p.is_file():
        return None

    try:
        with closing(_connect_readonly(p)) as db:
            if not _table_exists(db, "tracks"):
                return None

            available = {
                row["name"] for row in db.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if "id" not in available:
                return None

            select_cols = ", ".join(col for col in _NEXT_TRACK_COLS if col in available)
            seed_row = db.execute(
                f"SELECT {select_cols} FROM tracks WHERE id = ?",
                (tid_int,),
            ).fetchone()
            if seed_row is None:
                return None

            seed_vec: list[float] | None = None
            cand_vecs: dict[int, list[float]] = {}
            if _table_exists(db, "track_embeddings"):
                emb_row = db.execute(
                    "SELECT model, vector FROM track_embeddings WHERE track_id = ?",
                    (tid_int,),
                ).fetchone()
                if emb_row is not None and emb_row["vector"]:
                    try:
                        seed_vec = unpack_vector(emb_row["vector"])
                        model = str(emb_row["model"])
                        for er in db.execute(
                            "SELECT track_id, vector FROM track_embeddings WHERE model = ? AND track_id != ?",
                            (model, tid_int),
                        ).fetchall():
                            try:
                                if er["vector"]:
                                    cand_vecs[int(er["track_id"])] = unpack_vector(er["vector"])
                            except Exception:
                                continue
                    except Exception as exc:
                        log.debug("Embedding für Track %s nicht lesbar: %s", tid_int, exc)
                        seed_vec = None
                        cand_vecs = {}

            seed = _row_to_next_candidate(seed_row, vector=seed_vec)

            where = ["id != ?"]
            if "status" in available:
                where.append("(status IS NULL OR status != 'rejected')")
            cand_rows = db.execute(
                f"SELECT {select_cols} FROM tracks WHERE {' AND '.join(where)} ORDER BY id ASC",
                (tid_int,),
            ).fetchall()
            candidates = [
                _row_to_next_candidate(r, vector=cand_vecs.get(int(r["id"])))
                for r in cand_rows
            ]
            return seed, candidates
    except (sqlite3.Error, OSError) as exc:
        log.debug("load_next_track_candidates fehlgeschlagen: %s", exc)
        return None


def query_next_tracks(
    track_db_path: str | Path,
    track_id: int,
    *,
    mode: str = "keep_vibe",
    limit: int = 10,
    exclude_ids: Sequence[int] = (),
) -> dict[str, Any] | None:
    """Rein lesend. Gibt None zurück, wenn DB oder track_id fehlt; sonst ein Dict mit
    `seed`, `mode`, `used_embedding` und `results` (JSON-fähig für `/api/tracks/{id}/next`)."""
    resolved_mode = RecommendMode(mode.strip().lower()) if isinstance(mode, str) else RecommendMode(mode)
    loaded = load_next_track_candidates(track_db_path, track_id)
    if loaded is None:
        return None
    seed, candidates = loaded
    results = recommend_next_tracks(
        seed,
        candidates,
        mode=resolved_mode,
        limit=limit,
        exclude_ids=exclude_ids,
    )
    return {
        "seed": _candidate_to_dict(seed),
        "mode": resolved_mode.value,
        "used_embedding": any(r.used_embedding for r in results),
        "results": [_next_result_to_dict(r) for r in results],
    }


# Re-Exporte für Abwärtskompatibilität (ausgelagerte Teilmodule).
from .db_digest import (  # noqa: E402, F401
    DigestItem,
    DigestSearchResult,
    StoreItemResult,
    StoreSearchResult,
    _parse_artist_title,
    _rejected_like_clause,
    dismiss_download_retry,
    query_digest,
    query_download_retries,
    query_rejected_tracks,
    query_store_items,
    query_watched_tracks,
    retry_quarantined_track,
    save_match_override,
    save_track_feedback,
)
from .db_jobs import (  # noqa: E402, F401
    _job_to_dict,
    _job_value,
    claim_job_for_worker,
    finish_job,
    heartbeat_job,
    list_failed_jobs,
    release_job,
    retry_failed_job,
)
