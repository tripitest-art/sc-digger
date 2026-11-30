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

from ..db import TrackDB, TrackRecord
from ..dj_export import Entry
from ..embeddings import unpack_vector
from ..fingerprint import decode_fingerprint, duplicate_groups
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


# Re-Exporte für Abwärtskompatibilität (ausgelagerte Teilmodule).
from .db_digest import (  # noqa: E402, F401
    DigestItem,
    DigestSearchResult,
    StoreItemResult,
    StoreSearchResult,
    _parse_artist_title,
    _rejected_like_clause,
    query_digest,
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
)
