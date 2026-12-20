"""Job-Queue-Abfragen und -Updates für die Worker-API (Issue #330)."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from enum import Enum
from pathlib import Path
from typing import Any

from ..cues import apply_cue_result
from ..db import JobRecord, TrackDB, log_activity
from ..redact import redact
from .common import _connect_readonly, _table_exists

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
        "attempts": job.attempts,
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


def release_job(
    track_db_path: str | Path,
    job_id: int,
    *,
    error: str | None = None,
) -> bool:
    """Stellt einen laufenden Job wieder auf ``pending`` zurück (z. B. bei VRAM-Mangel, #810).

    Nur Jobs im Status ``running`` werden zurückgestellt; ``error`` nimmt optional einen
    Hinweis auf. Legt eine fehlende DB-Datei nicht an und wirft nie.
    """
    if not Path(track_db_path).is_file():
        return False
    try:
        jid = int(job_id)
        with TrackDB(track_db_path) as db:
            cur = db.db.execute(
                "UPDATE jobs SET status = 'pending', error = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND status = 'running'",
                (error, jid),
            )
            db.db.commit()
            return cur.rowcount == 1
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
            final_status = status
            final_error = error
            if status == "completed" and _job_value(job.job_type) == "cues":
                if not apply_cue_result(db, int(job_id), result or {}, inbox_dir=inbox_dir):
                    final_status = "failed"
                    final_error = "keine verwertbaren Cues erkannt"
            db.update_job(int(job_id), final_status, result=result, error=final_error)
            updated = db.get_job_by_id(int(job_id))
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False
    return updated is not None and _job_value(updated.status) == final_status


def retry_failed_job(track_db_path: str | Path, job_id: int) -> dict[str, Any] | None:
    """Setzt einen fehlgeschlagenen Job atomar auf ``pending`` zurück.

    Nur Jobs im Status ``failed`` werden zurückgesetzt; ``error`` und ``result`` werden
    dabei geleert, ``attempts`` wird um 1 hochgezählt, und die Aktion landet im
    ``activity_log``. Legt eine fehlende DB-Datei nicht an und wirft nie.
    """
    if not Path(track_db_path).is_file():
        return None
    try:
        jid = int(job_id)
        with TrackDB(track_db_path) as db:
            job = db.get_job_by_id(jid)
            if job is None or _job_value(job.status) != "failed":
                return None
            cur = db.db.execute(
                "UPDATE jobs SET status = 'pending', attempts = COALESCE(attempts, 0) + 1, "
                "error = NULL, result = NULL, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'failed'",
                (jid,),
            )
            if cur.rowcount != 1:
                return None
            track = db.get_track_by_id(job.track_id)
            log_activity(
                db.db,
                "web",
                "job_retry",
                sc_id=track.sc_id if track is not None else None,
                detail=f"{_job_value(job.job_type)} #{jid}",
            )
            db.db.commit()
            updated = db.get_job_by_id(jid)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return None
    return _job_to_dict(updated) if updated is not None else None


def list_failed_jobs(track_db_path: str | Path, *, limit: int = 20) -> list[dict[str, Any]]:
    """Liefert die jüngsten fehlgeschlagenen Jobs samt Track-Metadaten (rein lesend).

    Fehlende Datei, fehlende Tabelle oder SQLite-Fehler liefern ``[]`` ohne Ausnahme.
    Fehlertexte werden über :func:`redact` bereinigt.
    """
    path = Path(track_db_path)
    if not path.is_file():
        return []
    lim = max(1, min(int(limit), 100))
    try:
        with closing(_connect_readonly(path)) as db:
            if not _table_exists(db, "jobs"):
                return []
            has_tracks = _table_exists(db, "tracks")
            if has_tracks:
                cols = {r["name"] for r in db.execute("PRAGMA table_info(tracks)").fetchall()}
                sc_id_sel = "t.sc_id AS sc_id" if "sc_id" in cols else "NULL AS sc_id"
                sql = (
                    f"SELECT j.id, j.track_id, j.job_type, j.status, j.error, j.updated_at, "
                    f"t.artist AS artist, t.title AS title, {sc_id_sel} "
                    "FROM jobs j LEFT JOIN tracks t ON t.id = j.track_id "
                    "WHERE j.status = 'failed' ORDER BY j.updated_at DESC, j.id DESC LIMIT ?"
                )
            else:
                sql = (
                    "SELECT id, track_id, job_type, status, error, updated_at, "
                    "NULL AS artist, NULL AS title, NULL AS sc_id "
                    "FROM jobs WHERE status = 'failed' ORDER BY updated_at DESC, id DESC LIMIT ?"
                )
            rows = db.execute(sql, (lim,)).fetchall()
    except (sqlite3.Error, OSError):
        return []

    return [
        {
            "id": int(r["id"]),
            "track_id": int(r["track_id"]),
            "job_type": str(r["job_type"] or ""),
            "status": str(r["status"] or ""),
            "error": redact(str(r["error"])) if r["error"] else None,
            "updated_at": str(r["updated_at"]) if r["updated_at"] else None,
            "artist": str(r["artist"]) if r["artist"] is not None else None,
            "title": str(r["title"]) if r["title"] is not None else None,
            "sc_id": int(r["sc_id"]) if r["sc_id"] is not None else None,
        }
        for r in rows
    ]
