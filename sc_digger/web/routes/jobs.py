"""Routen für die GPU-Worker-Job-Queue und den manuellen Workstation-Weckruf."""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from ...db import JobType, TrackDB
from ...embeddings import apply_embedding_result
from ..common import _audio_response, _connect_readonly, _require_json_content_type, _table_exists

log = logging.getLogger(__name__)
from ..database import claim_job_for_worker, finish_job, heartbeat_job
from ..workstation import read_state, start_run

router = APIRouter()


# Workstation-Lauf von Hand (Knopf auf der Statusseite, Issue #628).
# Normale def-Route, damit der synchrone Weckruf im Threadpool läuft.
@router.post("/api/gpu-wake")
def api_gpu_wake(request: Request):
    ct_err = _require_json_content_type(request, allow_empty_body=True)
    if ct_err is not None:
        return ct_err
    status, body = start_run(request.app.state.cfg)
    return JSONResponse(body, status_code=status)


@router.get("/api/gpu-wake/status")
def api_gpu_wake_status(request: Request):
    state = read_state(request.app.state.cfg)
    return JSONResponse(state.to_dict())


# Job-Queue für externe GPU-Worker (Issue #330): claimen, Lebenszeichen und Ergebnis
# melden über HTTP, damit die Workstation die Track-DB nicht per SMB/NFS einbinden muss.
# Gegen Cross-Origin Simple Requests aus fremden Browsern (CSRF) erzwingen die Endpunkte
# Content-Type: application/json (Issue #415); fremde Origins werden abgewiesen.
@router.post("/api/jobs/claim")
async def api_jobs_claim(request: Request):
    ct_err = _require_json_content_type(request)
    if ct_err is not None:
        return ct_err
    raw = await request.body()
    payload: dict = {}
    if raw.strip():
        try:
            payload = json.loads(raw)
        except Exception:
            return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)
    job_type = payload.get("job_type")
    job = claim_job_for_worker(
        request.app.state.cfg["state"]["track_db_path"], str(job_type) if job_type else None
    )
    return JSONResponse({"ok": True, "job": job})


@router.post("/api/jobs/{job_id}/heartbeat")
def api_jobs_heartbeat(request: Request, job_id: int):
    ct_err = _require_json_content_type(request, allow_empty_body=True)
    if ct_err is not None:
        return ct_err
    if heartbeat_job(request.app.state.cfg["state"]["track_db_path"], job_id):
        return JSONResponse({"ok": True})
    return JSONResponse(
        {"ok": False, "error": "Job nicht gefunden oder nicht im Status running"},
        status_code=404,
    )


@router.post("/api/jobs/{job_id}/complete")
async def api_jobs_complete(request: Request, job_id: int):
    ct_err = _require_json_content_type(request)
    if ct_err is not None:
        return ct_err
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)
    status = payload.get("status")
    # Der Status entscheidet über die Job-Tabelle; nur die beiden Endzustände sind gültig.
    if status not in ("completed", "failed"):
        return JSONResponse(
            {"ok": False, "error": "status muss completed oder failed sein"},
            status_code=422,
        )
    result = payload.get("result")
    if result is not None and not isinstance(result, dict):
        return JSONResponse(
            {"ok": False, "error": "result muss ein JSON-Objekt sein"},
            status_code=400,
        )
    cfg = request.app.state.cfg
    done = finish_job(
        cfg["state"]["track_db_path"],
        job_id,
        status,
        result=result,
        error=payload.get("error"),
        inbox_dir=(cfg.raw.get("download") or {}).get("inbox_dir"),
    )
    if done:
        if status == "completed":
            try:
                with TrackDB(cfg["state"]["track_db_path"]) as db:
                    job = db.get_job_by_id(job_id)
                    if job is not None and (job.job_type == JobType.EMBEDDING or job.job_type == "embedding"):
                        apply_embedding_result(db, job_id, result or {})
            except Exception as exc:
                log.warning("apply_embedding_result für Job %s fehlgeschlagen: %s", job_id, exc)
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "Job nicht gefunden"}, status_code=404)


@router.get("/api/jobs/{job_id}/audio")
def api_jobs_audio(request: Request, job_id: int):
    """Audiodatei zum Job, damit der GPU-Worker sie lokal analysieren kann.

    Gleiche Wurzeln und derselbe Schutz wie /api/audio/{track_id}: nur lesend,
    404 bei unbekanntem Job, fehlendem Track oder Datei außerhalb von Inbox/Sammlung.
    """
    cfg = request.app.state.cfg
    track_path: str | None = None
    try:
        with closing(_connect_readonly(cfg["state"]["track_db_path"])) as db:
            if _table_exists(db, "jobs") and _table_exists(db, "tracks"):
                row = db.execute(
                    "SELECT t.path FROM jobs j JOIN tracks t ON t.id = j.track_id WHERE j.id = ?",
                    (job_id,),
                ).fetchone()
                if row is not None:
                    track_path = row["path"]
    except sqlite3.Error:
        track_path = None
    if not track_path:
        return PlainTextResponse("Track nicht gefunden", status_code=404)
    return _audio_response(request, track_path, cfg)


def register(app) -> None:
    """Hängt die Routen dieses Bereichs an die App (Reihenfolge wie bisher)."""
    app.router.routes.extend(router.routes)
    if hasattr(app.router, "_mark_routes_changed"):
        app.router._mark_routes_changed()
