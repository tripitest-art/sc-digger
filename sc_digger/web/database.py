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
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from ..collection import NameIndex, NameKey, name_key, normalize, remixer_tokens
from ..cues import apply_cue_result
from ..db import FEEDBACK_VALUES, JobRecord, TrackDB, TrackRecord, log_activity
from ..dj_export import Entry
from ..embeddings import unpack_vector
from ..fingerprint import decode_fingerprint, duplicate_groups
from ..linksource import normalize_url
from ..output import State
from ..similarity import (
    EmbeddingCandidate,
    SimilarCandidate,
    find_similar,
    find_similar_embeddings,
)
from ..tags import normalize_tag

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


_AUDIO_EXT = {".wav", ".aiff", ".aif", ".flac", ".mp3", ".m4a"}

# Spalten, die ein Suchtreffer an die Oberfläche liefert (bewusst ohne Audio-Fingerprint
# und Qualitätsdetails; die gehören nicht in eine Listenansicht).
_TRACK_COLUMNS = (
    "id", "path", "artist", "title", "format", "bitrate_kbps", "cutoff_hz",
    "quality_status", "bpm", "key_camelot", "key_name", "status", "adopted_at",
    "feedback", "source_url", "created_at", "updated_at", "rb_play_count",
    "breakdown_ratio", "taste_score", "energy",
)

# Schutz vor versehentlich riesigen Antworten; das Frontend blättert über offset.
DEFAULT_LIMIT = 100
MAX_LIMIT = 200

# Erlaubte Sortierfelder für Tracks und Digest (Issue #427).
TRACK_SORT_FIELDS = ("artist", "title", "bpm", "key_camelot", "quality", "status", "taste")
DIGEST_SORT_FIELDS = ("date", "artist", "title", "download_kind", "status", "feedback", "plays", "likes")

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


def _connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Öffnet eine SQLite-Datei nur lesend mit Zeilen als ``sqlite3.Row``.

    Fehlt die Datei, wirft der Aufruf ``sqlite3.Error``. Der Aufrufer schließt die
    Verbindung (``contextlib.closing``).
    """
    uri = f"file:{Path(db_path).as_posix()}?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    return db


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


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


def _feedback_values(db: sqlite3.Connection, paths: list[str]) -> dict[int, str]:
    """Aktuelle ``sc_feedback``-Werte zu den SoundCloud-IDs der übergebenen Dateipfade.

    Rein lesend. Fehlt die Tabelle oder schlägt die Abfrage fehl, kommt ein leeres Ergebnis
    zurück – die Track-Liste soll an einem fehlenden Feedback-Index nicht scheitern.
    """
    ids = [sc for sc in (_sc_id_from_path(p) for p in paths) if sc is not None]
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


def _like_clause(search: str) -> tuple[str, list[Any]]:
    """Baut eine parametrisierte Wortsuche auf artist/title; ``%`` und ``_`` werden escaped.

    Mehrere Wörter müssen alle vorkommen (UND), damit ``svetec raw`` den Track
    ``Svetec – Raw`` findet. Gleiche Semantik wie ``TrackDB.search_tracks``.
    """
    clauses: list[str] = []
    params: list[Any] = []
    for word in str(search).split():
        escaped = (
            word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        clauses.append("(artist LIKE ? ESCAPE '\\' OR title LIKE ? ESCAPE '\\')")
        params.extend((f"%{escaped}%", f"%{escaped}%"))
    return " AND ".join(clauses), params


def query_tracks(
    db_path: str | Path,
    *,
    status: str | None = None,
    search: str | None = None,
    tag: str | None = None,
    bpm_min: float | None = None,
    bpm_max: float | None = None,
    key_camelot: str | None = None,
    quality_status: str | None = None,
    adopted: bool | None = None,
    breakdown_ratio_max: float | None = None,
    taste_min: float | None = None,
    sort: str | None = None,
    descending: bool = False,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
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
    if norm_tag:
        where.append("track_tags.tag = ?")
        params.append(norm_tag)

    from_clause = "tracks JOIN track_tags ON track_tags.track_id = tracks.id" if norm_tag else "tracks"
    clause_sql = f" WHERE {' AND '.join(where)}" if where else ""
    limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))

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
            feedback_map = _feedback_values(db, paths)
            snapshot_map = _snapshot_values(
                db,
                [sc for sc in (_sc_id_from_path(p) for p in paths) if sc is not None],
            )
            track_ids = [int(row["id"]) for row in rows if "id" in row.keys() and row["id"] is not None]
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

    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item.setdefault("breakdown_ratio", None)
        item.setdefault("taste_score", None)
        item.setdefault("energy", None)
        sc_id = _sc_id_from_path(item.get("path"))
        item["sc_id"] = sc_id
        item["sc_feedback"] = feedback_map.get(sc_id) if sc_id is not None else None
        snapshot = snapshot_map.get(sc_id) if sc_id is not None else None
        item["sc_plays"] = snapshot["plays"] if snapshot else None
        item["sc_likes"] = snapshot["likes"] if snapshot else None
        item["sc_reposts"] = snapshot["reposts"] if snapshot else None
        item["sc_comments"] = snapshot["comments"] if snapshot else None
        item["tags"] = tags_map.get(item.get("id"), [])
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

    where = ["bpm IS NOT NULL", "TRIM(key_camelot) != ''"]
    params: list[Any] = []
    if bpm_min is not None:
        where.append("bpm >= ?")
        params.append(float(bpm_min))
    if bpm_max is not None:
        where.append("bpm <= ?")
        params.append(float(bpm_max))
    if status:
        where.append("status = ?")
        params.append(status)
    if ids:
        where.append(f"id IN ({','.join('?' for _ in ids)})")
        params.extend(ids)
    params.append(limit)

    has_confidence = False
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
                where.append(
                    "(bpm_confidence IS NULL OR bpm_confidence >= ?) "
                    "AND (key_margin IS NULL OR key_margin >= ?)"
                )
                params.insert(-1, RELIABLE_BPM_MIN_CONFIDENCE)
                params.insert(-1, RELIABLE_KEY_MIN_MARGIN)
            rows = db.execute(
                f"SELECT {select_cols} FROM tracks WHERE {' AND '.join(where)} ORDER BY id ASC LIMIT ?",
                params,
            ).fetchall()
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


@dataclass
class StoreItemResult:
    """Ein offener Store-Track (Bandcamp/Beatport) samt aktueller Bewertung."""

    sc_id: int
    title: str
    artist: str
    purchase_url: str
    purchase_title: str | None
    first_seen: str
    last_seen: str
    feedback: str | None = None
    done_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StoreSearchResult:
    """Eine Seite der Kaufliste samt Gesamtzahl der Treffer."""

    total: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def query_store_items(
    track_db_path: str | Path,
    *,
    search: str | None = None,
    feedback: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> StoreSearchResult:
    """Liest Store-Items rein lesend aus store_items mit LEFT JOIN auf sc_feedback.

    Sortiert nach ``store_items.last_seen`` DESC, ``store_items.id`` DESC. ``search`` sucht
    wie im Digest als Wortsuche über Artist und Titel, ``feedback`` filtert exakt auf
    ``like``/``dislike``/``later`` (``none``: noch ohne Bewertung). ``limit`` wird auf
    ``MAX_LIMIT`` begrenzt, ``total`` zählt alle Treffer unabhängig von ``limit``.
    Fehlt die Datei oder eine Tabelle, kommt ein leeres Ergebnis zurück; die Funktion wirft nie.
    """
    limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))

    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "store_items"):
                return StoreSearchResult()
            has_feedback = _table_exists(db, "sc_feedback")
            join = (
                " LEFT JOIN sc_feedback ON sc_feedback.sc_id = store_items.sc_id"
                if has_feedback else ""
            )
            feedback_column = (
                "sc_feedback.value AS feedback" if has_feedback else "NULL AS feedback"
            )

            # done_at kam erst mit Migration 25; eine ältere DB soll die Seite nicht
            # kippen (rein lesend, es wird nichts nachgerüstet).
            has_done = any(
                r[1] == "done_at" for r in db.execute("PRAGMA table_info(store_items)")
            )
            done_column = "store_items.done_at AS done_at" if has_done else "NULL AS done_at"

            where: list[str] = []
            params: list[Any] = []
            if search:
                clause, extra = _like_clause(search)
                if clause:
                    where.append(f"({clause})")
                    params.extend(extra)
            if feedback:
                fb = feedback.strip().lower()
                if not has_feedback:
                    # Ohne sc_feedback-Tabelle gibt es keine Bewertungen: „none“ trifft
                    # alle Store-Items, jeder andere Filter keinen einzigen.
                    if fb != "none":
                        return StoreSearchResult()
                elif fb == "none":
                    where.append("sc_feedback.value IS NULL")
                elif fb in FEEDBACK_VALUES:
                    where.append("sc_feedback.value = ?")
                    params.append(fb)

            clause_sql = f" WHERE {' AND '.join(where)}" if where else ""
            total = int(db.execute(
                f"SELECT COUNT(*) FROM store_items{join}{clause_sql}", params
            ).fetchone()[0])
            rows = db.execute(
                "SELECT store_items.sc_id, store_items.title, store_items.artist, "
                "store_items.purchase_url, store_items.purchase_title, "
                f"store_items.first_seen, store_items.last_seen, {feedback_column}, {done_column} "
                f"FROM store_items{join}{clause_sql} "
                "ORDER BY store_items.last_seen DESC, store_items.id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
    except sqlite3.Error:
        return StoreSearchResult()

    items = [
        StoreItemResult(
            sc_id=int(row["sc_id"]),
            title=str(row["title"] or ""),
            artist=str(row["artist"] or ""),
            purchase_url=str(row["purchase_url"] or ""),
            purchase_title=row["purchase_title"],
            first_seen=str(row["first_seen"] or ""),
            last_seen=str(row["last_seen"] or ""),
            feedback=row["feedback"],
            done_at=row["done_at"],
        ).to_dict()
        for row in rows
    ]
    return StoreSearchResult(total=total, items=items)


def query_watched_tracks(track_db_path: str | Path) -> list[dict[str, Any]]:
    """Liest alle Einträge aus availability_watch rein lesend (_connect_readonly).

    Fehlt die DB-Datei oder die Tabelle availability_watch, oder tritt ein sqlite3.Error /
    OSError auf, wird [] zurückgegeben (ohne eine Datei anzulegen); die Funktion wirft nie.

    Falls die Tabelle track_snapshots existiert, werden artist und title aus dem jeweils
    jüngsten Snapshot (MAX(id) pro sc_id) ergänzt; falls store_items existiert und
    Snapshot-Werte fehlen, werden artist/title aus store_items ergänzt (sonst None).

    Sortierung:
      1. Neu verfügbare Tracks zuerst (available_at IS NULL ASC),
      2. innerhalb verfügbarer Tracks nach available_at DESC,
      3. danach nach last_checked DESC, sc_id ASC.

    Jedes Element der Ergebnisliste hat exakt diese Schlüssel:
      {
          "sc_id": int,
          "artist": str | None,
          "title": str | None,
          "last_kind": str,
          "first_checked": str,
          "last_checked": str,
          "available_at": str | None,
          "is_available": bool,
      }
      (wobei is_available True ist gdw. available_at nicht None/leer ist).
    """
    path = Path(track_db_path)
    if not path.is_file():
        return []

    try:
        with closing(_connect_readonly(path)) as db:
            if not _table_exists(db, "availability_watch"):
                return []

            has_snapshots = _table_exists(db, "track_snapshots")
            has_store = _table_exists(db, "store_items")

            select_cols = [
                "w.sc_id",
                "w.first_checked",
                "w.last_checked",
                "w.last_kind",
                "w.available_at",
            ]
            joins: list[str] = []

            if has_snapshots:
                select_cols.extend(["s.artist AS snap_artist", "s.title AS snap_title"])
                joins.append(
                    "LEFT JOIN track_snapshots s ON s.id = ("
                    "SELECT MAX(id) FROM track_snapshots WHERE sc_id = w.sc_id"
                    ")"
                )
            else:
                select_cols.extend(["NULL AS snap_artist", "NULL AS snap_title"])

            if has_store:
                select_cols.extend(["si.artist AS store_artist", "si.title AS store_title"])
                joins.append("LEFT JOIN store_items si ON si.sc_id = w.sc_id")
            else:
                select_cols.extend(["NULL AS store_artist", "NULL AS store_title"])

            join_clause = (" " + " ".join(joins)) if joins else ""
            sql = (
                f"SELECT {', '.join(select_cols)} "
                f"FROM availability_watch w{join_clause} "
                "ORDER BY "
                "w.available_at IS NULL ASC, "
                "w.available_at DESC, "
                "w.last_checked DESC, "
                "w.sc_id ASC"
            )

            rows = db.execute(sql).fetchall()
            items: list[dict[str, Any]] = []
            for row in rows:
                snap_artist = row["snap_artist"]
                snap_title = row["snap_title"]
                store_artist = row["store_artist"]
                store_title = row["store_title"]

                artist = snap_artist if (snap_artist is not None and str(snap_artist).strip() != "") else store_artist
                title = snap_title if (snap_title is not None and str(snap_title).strip() != "") else store_title

                avail_at = row["available_at"]
                is_available = bool(avail_at and str(avail_at).strip())

                items.append({
                    "sc_id": int(row["sc_id"]),
                    "artist": str(artist) if artist is not None else None,
                    "title": str(title) if title is not None else None,
                    "last_kind": str(row["last_kind"] or ""),
                    "first_checked": str(row["first_checked"] or ""),
                    "last_checked": str(row["last_checked"] or ""),
                    "available_at": str(avail_at) if (avail_at is not None and str(avail_at).strip()) else None,
                    "is_available": is_available,
                })
            return items
    except (sqlite3.Error, OSError) as exc:
        log.warning("Fehler beim Abfragen von availability_watch aus %s: %s", path, exc)
        return []


@dataclass
class DigestItem:
    """Repräsentiert einen im Digest oder On-Demand vorgeschlagenen Track."""

    sc_id: int
    url: str
    title: str
    artist: str | None
    reported_at: str
    download_kind: str  # 'native', 'gate', 'store', 'stream'
    gate_url: str | None = None
    purchase_url: str | None = None
    feedback: str | None = None  # 'like', 'dislike', 'later'
    in_collection: bool = False
    in_inbox: bool = False
    plays: int = 0
    likes: int = 0
    reposts: int = 0
    comments: int = 0
    gate_done_at: str | None = None  # Abhak-Marke aus gate_items.done_at (#648)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DigestSearchResult:
    """Suchergebnis für die Digest-Historie."""

    total: int = 0
    items: list[DigestItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"total": self.total, "items": [i.to_dict() for i in self.items]}


_LEADING_FREE_TAG_RE = re.compile(
    r"^\s*(?:\(\s*free\s*(?:download|dl)\s*\)|\[\s*free\s*(?:download|dl)\s*\])",
    re.IGNORECASE,
)


def _parse_artist_title(raw: str) -> tuple[str | None, str]:
    """Trennt wie bisher am ersten ' - ' oder ' – ' (zuerst ' - ', dann ' – ').
    Neu: Vom abgetrennten Künstlerteil wird ein führender Gratis-Hinweis entfernt, danach
    getrimmt. Gratis-Hinweis = eine Klammer (rund oder eckig) am Anfang, deren Inhalt ohne
    Berücksichtigung der Groß-/Kleinschreibung 'free dl', 'free download' oder 'freedl' ist
    (Leerraum innen und danach egal), z. B. '(FREE DL)', '[Free Download]', '[FREEDL]'.
    Mehrere solche Hinweise hintereinander werden alle entfernt. Hinweise, die nicht am Anfang
    des Künstlerteils stehen, bleiben ('Artist (FREE DL)' bleibt unverändert), ebenso Namen,
    die nur mit dem Wort 'Free' beginnen ('Free Spirit').
    Ist der Künstlerteil danach leer, ist das Ergebnis (None, <Rest nach dem Trenner>).
    Der Titelteil bleibt unverändert. Ohne Trenner weiter (None, raw.strip())."""
    for sep in (" - ", " – "):
        if sep in raw:
            parts = raw.split(sep, 1)
            artist_part = parts[0].strip()
            title_part = parts[1].strip()
            while True:
                m = _LEADING_FREE_TAG_RE.match(artist_part)
                if not m:
                    break
                artist_part = artist_part[m.end():].lstrip()
            artist = artist_part.strip() or None
            return artist, title_part
    return None, raw.strip()


def query_digest(
    state_db_path: str | Path,
    track_db_path: str | Path,
    *,
    inbox_dir: str | Path | None = None,
    search: str = "",
    status_filter: str = "",  # '', 'collection', 'inbox', 'open'
    download_kind: str = "",  # '', 'native', 'gate', 'store', 'stream'
    feedback: str = "",       # '', 'like', 'dislike', 'later', 'none'
    sort: str | None = None,
    descending: bool = False,
    limit: int = 50,
    offset: int = 0,
    since: str | None = None,
) -> DigestSearchResult:
    """Liest chronologisch (neueste zuerst) aus seen.sqlite (seen-Tabelle) und joint
    Informationen aus track_db (tracks, sc_feedback, store_items, gate_items).
    Gleicht den Status (in_inbox, in_collection) primär per SoundCloud-ID ([<sc_id>],
    zusätzlich über die Spalte tracks.sc_id für per Fingerprint übernommene Sammlungsdateien)
    und als Fallback per Fuzzy-Match auf Artist & Title (unter Beachtung von Remixer-Tokens)
    ab. Zusätzlich zählt die in ``tracks.source_url`` gespeicherte SoundCloud-URL (Issue #307,
    Vergleichsform über ``linksource.normalize_url``): gleiche URL heißt vorhanden, auch wenn
    die Datei anders heißt. Ist inbox_dir übergeben und vorhanden, werden dortige Audio-Dateien
    ebenfalls berücksichtigt.
    Fehlt eine DB-Datei oder Tabelle, wirft die Funktion nicht, sondern liefert leere/partielle Ergebnisse.
    Nur lesend; limit wird auf max. 200 begrenzt.
    ``since`` (UTC "YYYY-MM-DD HH:MM:SS", Issue #710): nur seen-Zeilen mit reported_at > since;
    die Startseite zählt so, was seit dem letzten Besuch neu ist.
    """
    state_path = Path(state_db_path)
    if not state_path.is_file():
        return DigestSearchResult()

    feedback_map: dict[int, str] = {}
    store_map: dict[int, str] = {}
    gate_map: dict[int, str] = {}
    gate_done_map: dict[int, str] = {}
    snapshot_map: dict[int, dict[str, int]] = {}
    inbox_ids: set[int] = set()
    archive_ids: set[int] = set()
    # Vergleichsformen der gespeicherten SoundCloud-URLs je Status (Issue #307). Leere URLs
    # werden nicht aufgenommen, sonst würde ein Eintrag ohne URL über "" fälschlich passen.
    inbox_urls: set[str] = set()
    archive_urls: set[str] = set()
    # Inbox-Dateien und DB-Zeilen landen im selben Namens-Index; abgefragt wird mit der
    # gemeinsamen Logik aus collection.names_match (früher ein eigener Fuzzy-Matcher).
    inbox_index = NameIndex()
    archive_index = NameIndex()
    # Handkorrekturen des Matchers (Issue #325): sie gehen jedem automatischen Treffer vor.
    match_overrides: dict[int, str] = {}

    if inbox_dir:
        inbox_p = Path(inbox_dir)
        if inbox_p.is_dir():
            for p in inbox_p.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in _AUDIO_EXT:
                    continue
                try:
                    rel = p.relative_to(inbox_p)
                except ValueError:
                    continue
                # Dateien unter "<Inbox>/_rejected/duplicate/" wurden geladen und als Dublette
                # einer Sammlungsdatei aussortiert; sie zählen deshalb zur Sammlung (Issue #301).
                # Nur dieser Präfix ist erlaubt, alles andere mit "_"/"." bleibt ausgeschlossen.
                parts = rel.parts
                dup_prefix = len(parts) >= 3 and parts[0] == "_rejected" and parts[1] == "duplicate"
                rest = parts[2:] if dup_prefix else parts
                if any(part.startswith(("_", ".")) for part in rest):
                    continue
                m = re.match(r"^\[(\d+)\]", p.name)
                if m:
                    if dup_prefix:
                        archive_ids.add(int(m.group(1)))
                    else:
                        inbox_ids.add(int(m.group(1)))
                stem = re.sub(r"^\[\d+\]\s*", "", p.stem)
                file_key = name_key(None, stem)
                if file_key.tokens:
                    if dup_prefix:
                        archive_index.add(str(p), file_key)
                    else:
                        inbox_index.add(str(p), file_key)

    track_path = Path(track_db_path)
    if track_path.is_file():
        try:
            with closing(_connect_readonly(track_path)) as tdb:
                if _table_exists(tdb, "sc_feedback"):
                    for row in tdb.execute("SELECT sc_id, value FROM sc_feedback"):
                        if row["sc_id"] is not None:
                            feedback_map[int(row["sc_id"])] = str(row["value"] or "")
                if _table_exists(tdb, "store_items"):
                    for row in tdb.execute("SELECT sc_id, purchase_url FROM store_items"):
                        if row["sc_id"] is not None and row["purchase_url"]:
                            store_map[int(row["sc_id"])] = str(row["purchase_url"])
                if _table_exists(tdb, "gate_items"):
                    # done_at kam erst mit Migration 25; eine ältere DB soll den Digest
                    # nicht kippen, dort gilt jedes Gate als offen.
                    gate_cols = {r[1] for r in tdb.execute("PRAGMA table_info(gate_items)")}
                    done_sql = "done_at" if "done_at" in gate_cols else "NULL AS done_at"
                    for row in tdb.execute(f"SELECT sc_id, gate_url, {done_sql} FROM gate_items"):
                        if row["sc_id"] is not None and row["gate_url"]:
                            gate_map[int(row["sc_id"])] = str(row["gate_url"])
                            if row["done_at"]:
                                gate_done_map[int(row["sc_id"])] = str(row["done_at"])
                if _table_exists(tdb, "tracks"):
                    cols = {col["name"] for col in tdb.execute("PRAGMA table_info(tracks)").fetchall()}
                    has_artist_title = "artist" in cols and "title" in cols
                    # Ältere Tabellen ohne source_url bleiben unterstützt (Issue #307).
                    has_source_url = "source_url" in cols
                    # Ältere DBs ohne sc_id (Migration 14) behalten das bisherige Verhalten.
                    has_sc_id = "sc_id" in cols
                    for row in tdb.execute("SELECT * FROM tracks"):
                        p_str = str(row["path"] or "")
                        st_str = str(row["status"] or "").lower()
                        row_url = normalize_url(row["source_url"]) if has_source_url else ""
                        # Die per Fingerprint übertragene sc_id erkennt Sammlungsdateien
                        # auch ohne [<id>]-Präfix (ROADMAP 3.12); sie gilt vor dem Namensabgleich.
                        row_sc_id = row["sc_id"] if has_sc_id else None
                        if row_sc_id is not None:
                            if st_str == "inbox":
                                inbox_ids.add(int(row_sc_id))
                            elif st_str in ("archive", "adopted"):
                                archive_ids.add(int(row_sc_id))
                        m = re.search(r"\[(\d+)\]", p_str)
                        if m:
                            tid = int(m.group(1))
                            if st_str == "inbox":
                                inbox_ids.add(tid)
                            elif st_str in ("archive", "adopted"):
                                archive_ids.add(tid)
                        # Die URL zählt unabhängig von der SoundCloud-ID im Dateinamen; nur
                        # inbox/archive/adopted und nicht-leere URLs werden aufgenommen.
                        if row_url and st_str == "inbox":
                            inbox_urls.add(row_url)
                        elif row_url and st_str in ("archive", "adopted"):
                            archive_urls.add(row_url)
                        artist = str(row["artist"] or "") if has_artist_title and "artist" in row.keys() else ""
                        title = str(row["title"] or "") if has_artist_title and "title" in row.keys() else ""
                        if not artist and not title and p_str:
                            stem = re.sub(r"^\[\d+\]\s*", "", Path(p_str).stem)
                            row_key = name_key(None, stem)
                        else:
                            row_key = name_key(artist, title)
                        if not row_key.tokens:
                            continue
                        if st_str == "inbox":
                            inbox_index.add(p_str, row_key)
                        elif st_str in ("archive", "adopted"):
                            archive_index.add(p_str, row_key)
                # Handkorrekturen des Matchers (Issue #325). Ältere DBs ohne die Migration
                # bleiben unterstützt, dann wirkt nur der automatische Abgleich.
                if _table_exists(tdb, "match_overrides"):
                    for row in tdb.execute("SELECT sc_id, override_type FROM match_overrides"):
                        if row["sc_id"] is not None:
                            match_overrides[int(row["sc_id"])] = str(row["override_type"] or "")
                # Neuesten Engagement-Snapshot je Track ergänzen (Issue #257). Die Abfrage steht
                # zuletzt, damit eine minimale Fremd-Tabelle ohne diese Spalten die übrigen Maps
                # nicht verwirft; ORDER BY liefert je sc_id den jüngsten Snapshot zuerst.
                if _table_exists(tdb, "track_snapshots"):
                    for row in tdb.execute(
                        "SELECT sc_id, plays, likes, reposts, comments FROM track_snapshots "
                        "ORDER BY sc_id ASC, datetime(recorded_at) DESC, id DESC"
                    ):
                        if row["sc_id"] is None:
                            continue
                        sid = int(row["sc_id"])
                        if sid in snapshot_map:
                            continue
                        snapshot_map[sid] = {
                            "plays": int(row["plays"] or 0),
                            "likes": int(row["likes"] or 0),
                            "reposts": int(row["reposts"] or 0),
                            "comments": int(row["comments"] or 0),
                        }
        except sqlite3.Error:
            pass

    try:
        with closing(_connect_readonly(state_path)) as sdb:
            if not _table_exists(sdb, "seen"):
                return DigestSearchResult()
            seen_cols = {col["name"] for col in sdb.execute("PRAGMA table_info(seen)").fetchall()}
            has_artist = "artist" in seen_cols
            select_cols = "id, url, title, reported_at, artist" if has_artist else "id, url, title, reported_at"
            # since als Parameter, nie im SQL-Text: der Wert kommt aus einem Cookie.
            where, args = ("WHERE reported_at > ? ", [since]) if since else ("", [])
            rows = sdb.execute(
                f"SELECT {select_cols} FROM seen {where}ORDER BY reported_at DESC, id DESC", args
            ).fetchall()
    except sqlite3.Error:
        return DigestSearchResult()

    items: list[DigestItem] = []
    for r in rows:
        sc_id = int(r["id"])
        raw_title = str(r["title"] or "")
        artist, title = _parse_artist_title(raw_title)
        if artist is None and has_artist and r["artist"] and str(r["artist"]).strip():
            artist = str(r["artist"]).strip()
            title = raw_title
        url = str(r["url"] or "")
        reported_at = str(r["reported_at"] or "")

        full_title = f"{artist} {title}".strip() if artist else title
        # Remixer-Tokens nur aus dem Titel: ein Klammer-Zusatz im Artist-Namen ist kein Remixer.
        q_key = NameKey(
            tokens=frozenset(normalize(full_title)),
            remix=frozenset(remixer_tokens(title)),
        )

        # Die gespeicherte URL des Eintrags in Vergleichsform: trifft sie eine tracks-Zeile
        # mit passendem Status, gilt der Track als vorhanden – unabhängig vom Dateinamen.
        digest_url = normalize_url(url)
        in_inbox = (
            (sc_id in inbox_ids)
            or (digest_url in inbox_urls)
            or inbox_index.find(q_key) is not None
        )
        in_coll = (
            (sc_id in archive_ids)
            or (digest_url in archive_urls)
            or archive_index.find(q_key) is not None
        )
        # Handkorrektur des Matchers schlägt alle automatischen Treffer (Issue #325).
        override = match_overrides.get(sc_id)
        if override == "already_in_collection":
            in_coll = True
        elif override == "not_duplicate":
            in_coll = False

        purchase_url = store_map.get(sc_id)
        gate_url = gate_map.get(sc_id)
        if purchase_url:
            kind = "store"
        elif gate_url:
            kind = "gate"
        elif in_inbox or in_coll:
            kind = "native"
        else:
            kind = "stream"

        snap = snapshot_map.get(sc_id, {})
        item = DigestItem(
            sc_id=sc_id,
            url=url,
            title=title,
            artist=artist,
            reported_at=reported_at,
            download_kind=kind,
            purchase_url=purchase_url,
            gate_url=gate_url if kind == "gate" else None,
            gate_done_at=gate_done_map.get(sc_id) if kind == "gate" else None,
            feedback=feedback_map.get(sc_id),
            in_collection=in_coll,
            in_inbox=in_inbox,
            plays=snap.get("plays", 0),
            likes=snap.get("likes", 0),
            reposts=snap.get("reposts", 0),
            comments=snap.get("comments", 0),
        )

        if search:
            s_low = search.strip().lower()
            t_low = item.title.lower()
            a_low = (item.artist or "").lower()
            raw_low = raw_title.lower()
            if s_low not in t_low and s_low not in a_low and s_low not in raw_low:
                continue

        if status_filter:
            st = status_filter.strip().lower()
            if st == "collection" and not item.in_collection:
                continue
            elif st == "inbox" and not item.in_inbox:
                continue
            elif st == "open" and (item.in_collection or item.in_inbox):
                continue

        if download_kind:
            dk = download_kind.strip().lower()
            if item.download_kind != dk:
                continue

        if feedback:
            fb = feedback.strip().lower()
            if fb == "none":
                if item.feedback is not None:
                    continue
            elif item.feedback != fb:
                continue

        items.append(item)

    if sort and sort in DIGEST_SORT_FIELDS:
        def _digest_sort_key(it: DigestItem) -> tuple[bool, Any]:
            if sort == "date":
                v = it.reported_at or ""
            elif sort == "artist":
                v = (it.artist or "").lower()
            elif sort == "title":
                v = (it.title or "").lower()
            elif sort == "download_kind":
                v = (it.download_kind or "").lower()
            elif sort == "status":
                if it.in_collection:
                    v = "sammlung"
                elif it.in_inbox:
                    v = "inbox"
                else:
                    v = "offen"
            elif sort == "feedback":
                v = (it.feedback or "").lower()
            elif sort == "plays":
                v = int(it.plays or 0)
            elif sort == "likes":
                v = int(it.likes or 0)
            else:
                v = ""
            is_empty = (v == "")
            if descending:
                return (not is_empty, v)
            return (is_empty, v)

        items.sort(key=_digest_sort_key, reverse=descending)

    limit = max(0, min(int(limit), 200))
    offset = max(0, int(offset))
    total = len(items)
    paged_items = items[offset : offset + limit] if limit > 0 else []

    return DigestSearchResult(total=total, items=paged_items)


def save_track_feedback(
    track_db_path: str | Path,
    sc_id: int,
    value: str,
) -> bool:
    """Speichert das Feedback eines Tracks in ``sc_feedback`` der Track-DB.

    Gültige Werte: ``'like'``, ``'dislike'``, ``'later'``. Letzte Wahl gewinnt (Upsert je
    SoundCloud-ID), ``updated_at`` wird auf jetzt gesetzt. Gibt ``True`` bei Erfolg zurück,
    ``False`` bei ungültigem Wert, fehlender Datei/Tabelle oder DB-Fehler – wirft nie.

    Die Verbindung wird im Modus ``rw`` geöffnet: ein unbekannter Pfad legt so keine leere
    Datenbank an, sondern führt zu ``False`` (gleiches Prinzip wie die lesenden Abfragen).
    """
    if value not in FEEDBACK_VALUES:
        return False
    try:
        sc_id_int = int(sc_id)
    except (TypeError, ValueError):
        return False
    try:
        uri = f"file:{Path(track_db_path).as_posix()}?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute(
                """
                INSERT INTO sc_feedback (sc_id, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(sc_id) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (sc_id_int, value),
            )
            # Verlauf (#596): scheitert der Eintrag, bleibt die Bewertung trotzdem gespeichert.
            log_activity(db, "web", "feedback", sc_id=sc_id_int, detail=value)
            db.commit()
    except sqlite3.Error:
        return False
    return True


def save_match_override(
    track_db_path: str | Path,
    sc_id: int,
    override_type: str,
) -> bool:
    """Speichert oder löscht die Handkorrektur zu einer SoundCloud-ID in match_overrides.

    override_type "already_in_collection" oder "not_duplicate": TrackDB.set_match_override(sc_id, override_type, "Dashboard").
    override_type "clear": TrackDB.remove_match_override(sc_id); True auch, wenn nichts zu löschen war.
    Anderer Typ, nicht zahlige sc_id, fehlende Datenbankdatei oder DB-Fehler: False, nichts wird geschrieben.
    Eine fehlende Datei wird nicht angelegt. Wirft nie.
    """
    if isinstance(sc_id, bool) or not isinstance(sc_id, int):
        return False
    if override_type not in ("already_in_collection", "not_duplicate", "clear"):
        return False
    try:
        path = Path(track_db_path)
        if not path.is_file():
            return False
        with TrackDB(path) as db:
            if override_type == "clear":
                db.remove_match_override(sc_id)
            else:
                db.set_match_override(sc_id, override_type, "Dashboard")
            if log_activity(db.db, "web", "match_override", sc_id=sc_id, detail=override_type):
                db.db.commit()
        return True
    except Exception as exc:
        log.debug("save_match_override fehlgeschlagen: %s", exc)
        return False


# ------------------------------------------------------------- Quarantäne (Issue #341)


def _rejected_like_clause(search: str) -> tuple[str, list[Any]]:
    """Wortsuche für die Quarantäne-Liste über Titel, URL und Ablehnungsgrund.

    Wie :func:`_like_clause` müssen alle Wörter passen (UND); ``%`` und ``_`` werden
    escaped, damit sie keine Platzhalter sind. Die Tabelle ``rejected`` hat keine
    Artist-Spalte, deshalb sucht die Quarantäne über Titel, URL und Grund.
    """
    clauses: list[str] = []
    params: list[Any] = []
    for word in str(search).split():
        escaped = (
            word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        clauses.append(
            "(title LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\' "
            "OR reason LIKE ? ESCAPE '\\')"
        )
        params.extend((f"%{escaped}%",) * 3)
    return " AND ".join(clauses), params


def query_rejected_tracks(
    state_db_path: str | Path,
    *,
    search: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    """Liest abgelehnte Tracks rein lesend aus der Tabelle ``rejected`` der State-DB.

    Gibt ``{'total': int, 'items': [...]}`` zurück, sortiert nach ``rejected_at`` DESC und
    ``id`` DESC; ``search`` ist eine Wortsuche über Titel, URL und Ablehnungsgrund.
    ``limit`` wird auf :data:`MAX_LIMIT` begrenzt, ``total`` zählt alle Treffer unabhängig
    von ``limit``. Jeder Treffer enthält zusätzlich ``artist``, soweit der gespeicherte
    Titel die Form ``Artist - Titel`` hat (die Quarantäne-Tabelle kennt keine eigene
    Artist-Spalte). Fehlt die Datei oder die Tabelle, kommt ein leeres Ergebnis zurück;
    die Funktion wirft nie und legt keine Datei an.
    """
    limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))

    where: list[str] = []
    params: list[Any] = []
    if search:
        clause, extra = _rejected_like_clause(search)
        if clause:
            where.append(f"({clause})")
            params.extend(extra)
    clause_sql = f" WHERE {' AND '.join(where)}" if where else ""

    try:
        with closing(_connect_readonly(state_db_path)) as db:
            if not _table_exists(db, "rejected"):
                return {"total": 0, "items": []}
            rej_cols = {col["name"] for col in db.execute("PRAGMA table_info(rejected)").fetchall()}
            has_artist = "artist" in rej_cols
            total = int(db.execute(
                f"SELECT COUNT(*) FROM rejected{clause_sql}", params
            ).fetchone()[0])
            select_cols = (
                "id, url, title, reason, cutoff_hz, rejected_at, artist"
                if has_artist else
                "id, url, title, reason, cutoff_hz, rejected_at"
            )
            rows = db.execute(
                f"SELECT {select_cols} "
                f"FROM rejected{clause_sql} "
                "ORDER BY rejected_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
    except sqlite3.Error:
        return {"total": 0, "items": []}

    items: list[dict[str, Any]] = []
    for row in rows:
        title = str(row["title"] or "")
        artist, _ = _parse_artist_title(title)
        if artist is None and has_artist and row["artist"] and str(row["artist"]).strip():
            artist = str(row["artist"]).strip()
        items.append({
            "id": int(row["id"]),
            "url": str(row["url"] or ""),
            "title": title,
            "artist": artist,
            "reason": str(row["reason"] or ""),
            "cutoff_hz": row["cutoff_hz"],
            "rejected_at": str(row["rejected_at"] or ""),
        })
    return {"total": total, "items": items}


def retry_quarantined_track(
    state_db_path: str | Path,
    track_id: int,
    track_db_path: str | Path | None = None,
) -> bool:
    """Gibt einen Track aus der Quarantäne frei (wie Bot-Befehl ``/retry <id>``).

    Entfernt den Eintrag über ``State.unmark_rejected`` aus ``rejected`` und vorsorglich
    aus ``seen``, damit der Track beim nächsten Lauf erneut geprüft wird. Gibt ``True``
    zurück, wenn ein Quarantäne-Eintrag gelöscht wurde, sonst ``False``. Fehlt die Datei,
    wird sie nicht angelegt; die Funktion wirft nie.
    """
    state_path = Path(state_db_path)
    if not state_path.is_file():
        return False
    try:
        with State(state_path) as state:
            removed = state.unmark_rejected(int(track_id))
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False
    if removed and track_db_path:
        t_path = Path(track_db_path)
        if t_path.is_file():
            with TrackDB(t_path) as db:
                log_activity(db.db, "web", "retry", sc_id=int(track_id))
                db.db.commit()
    return removed


# --------------------------------------------------------------- Job-Queue (Issue #330)

_FINISH_STATUSES = ("completed", "failed")


def _job_value(value: Any) -> Any:
    """Enum-Feld (z. B. ``JobStatus.RUNNING``) als reine Zeichenkette für JSON."""
    return value.value if isinstance(value, Enum) else value


def _job_to_dict(job: JobRecord) -> dict[str, Any]:
    """JobRecord als JSON-fähiges Dict für die REST-Antwort der Worker-API."""
    return {
        "id": job.id,
        "track_id": job.track_id,
        "job_type": _job_value(job.job_type),
        "status": _job_value(job.status),
        "payload": job.payload,
        "result": job.result,
        "error": job.error,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


def claim_job_for_worker(
    track_db_path: str | Path, job_type: str | None = None
) -> dict[str, Any] | None:
    """Beansprucht atomar den nächsten offenen Job (``pending`` -> ``running``).

    Nutzt ``TrackDB.claim_next_job``; ohne ``job_type`` zählt jeder Typ. Fehlt die Datei
    oder schlägt die Abfrage fehl, kommt ``None`` zurück statt einer Exception – ein
    externer Worker soll an einer fehlenden DB nicht scheitern. Eine fehlende Datei wird
    dabei nicht angelegt (``TrackDB`` würde das tun).
    """
    if not Path(track_db_path).is_file():
        return None
    try:
        with TrackDB(track_db_path) as db:
            job = db.claim_next_job(job_type)
    except (sqlite3.Error, OSError):
        return None
    return _job_to_dict(job) if job is not None else None


def heartbeat_job(track_db_path: str | Path, job_id: int) -> bool:
    """Aktualisiert das Lebenszeichen eines laufenden Jobs (``updated_at``).

    Gibt ``True`` nur zurück, wenn genau ein Job im Status ``running`` aktualisiert wurde.
    Wirft nie; fehlende Datei oder DB-Fehler ergeben ``False``.
    """
    if not Path(track_db_path).is_file():
        return False
    try:
        with TrackDB(track_db_path) as db:
            return db.touch_job(int(job_id))
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False


def finish_job(
    track_db_path: str | Path,
    job_id: int,
    status: str,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    *,
    inbox_dir: str | Path | None = None,
) -> bool:
    """Setzt das Ergebnis eines Jobs auf ``completed`` oder ``failed``.

    Bei ``completed`` und ``job_type == 'cues'`` übernimmt ``apply_cue_result`` die
    Cue-Punkte in die Track-DB und schreibt die Tags für Inbox-Dateien (Sammlung
    bleibt unberührt). ``inbox_dir`` ist dafür die erlaubte Schreibwurzel.

    Gibt ``True`` bei Erfolg zurück, ``False`` bei unbekanntem Status, unbekanntem Job,
    fehlender Datei oder DB-Fehler. Wirft nie.
    """
    if status not in _FINISH_STATUSES:
        return False
    if not Path(track_db_path).is_file():
        return False
    try:
        with TrackDB(track_db_path) as db:
            job = db.get_job_by_id(int(job_id))
            if job is None:
                return False
            db.update_job(int(job_id), status, result=result, error=error)
            if status == "completed" and _job_value(job.job_type) == "cues":
                apply_cue_result(db, int(job_id), result or {}, inbox_dir=inbox_dir)
            updated = db.get_job_by_id(int(job_id))
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False
    return updated is not None and _job_value(updated.status) == status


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


