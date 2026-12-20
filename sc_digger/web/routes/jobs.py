"""Routen für die GPU-Worker-Job-Queue und den manuellen Workstation-Weckruf."""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from ...db import JobType, TrackDB
from ...embeddings import apply_embedding_result
from ...gpu_wake import request_wake_after_enqueue
from ..common import (
    _audio_response,
    _connect_readonly,
    _require_json_content_type,
    _same_origin,
    _table_exists,
    mount_router,
)

log = logging.getLogger(__name__)
from ..database import (
    claim_job_for_worker,
    finish_job,
    heartbeat_job,
    list_failed_jobs,
    query_triage_counts,
    release_job,
    retry_failed_job,
)
from ..status import _read_job_summary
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


@router.post("/api/jobs/{job_id}/release")
async def api_jobs_release(request: Request, job_id: int):
    """Stellt einen laufenden Job wieder auf ``pending`` zurück (z. B. VRAM-Mangel, #810)."""
    ct_err = _require_json_content_type(request, allow_empty_body=True)
    if ct_err is not None:
        return ct_err
    raw = await request.body()
    error_hint: str | None = None
    if raw.strip():
        try:
            payload = json.loads(raw)
        except Exception:
            return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)
        val = payload.get("error")
        if val is not None:
            error_hint = str(val)
    if release_job(request.app.state.cfg["state"]["track_db_path"], job_id, error=error_hint):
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
        # Regel 7 („nicht still scheitern“): Der Worker meldet den Job als fertig, das Ergebnis
        # kam an — ob es übernommen wurde, ist eine zweite Frage. Ein Fehler dabei darf weder im
        # Log noch in der Antwort verschwinden, sonst fehlt dem Geschmacksmodell stillschweigend
        # ein Vektor und niemand merkt es.
        embedding_applied: bool | None = None
        if status == "completed":
            try:
                with TrackDB(cfg["state"]["track_db_path"]) as db:
                    job = db.get_job_by_id(job_id)
                    if job is not None and (job.job_type == JobType.EMBEDDING or job.job_type == "embedding"):
                        ergebnis = apply_embedding_result(db, job_id, result or {})
                        # Nur striktes True heißt „übernommen“. Liefert die Funktion None oder
                        # etwas anderes, gilt das als Fehlschlag: im Zweifel laut sein, sonst
                        # fehlt der Vektor wieder stillschweigend (Regel 7).
                        embedding_applied = ergebnis is True
            except Exception:
                log.exception("apply_embedding_result für Job %s fehlgeschlagen", job_id)
                embedding_applied = False
        antwort: dict[str, Any] = {"ok": True}
        if embedding_applied is not None:
            antwort["embedding_applied"] = embedding_applied
            if not embedding_applied:
                antwort["warning"] = "Embedding-Ergebnis wurde nicht übernommen"
                log.error("Job %s: Embedding-Ergebnis verworfen, Vektor fehlt in der Datenbank", job_id)
        return JSONResponse(antwort)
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


@router.post("/api/jobs/{job_id}/retry")
def api_jobs_retry(request: Request, job_id: int):
    """Setzt einen fehlgeschlagenen Pipeline-Job wieder auf ``pending`` (CSRF-geschützt)."""
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "Ungültige Herkunft"}, status_code=403)
    ct_err = _require_json_content_type(request, allow_empty_body=True)
    if ct_err is not None:
        return ct_err
    cfg = request.app.state.cfg
    job = retry_failed_job(cfg["state"]["track_db_path"], job_id)
    if job is None:
        return JSONResponse(
            {"ok": False, "error": "Job nicht gefunden oder nicht fehlgeschlagen"},
            status_code=404,
        )
    request_wake_after_enqueue(cfg)
    return JSONResponse({"ok": True, "job": job})


@router.get("/api/pipeline/summary")
def api_pipeline_summary(request: Request):
    """Kompakter Pipeline-Fortschritt für Triage-Leiste und Live-Polling (rein lesend)."""
    cfg = request.app.state.cfg
    state_cfg = cfg["state"]
    track_db = state_cfg["track_db_path"]
    state_db = state_cfg.get("db_path")
    job_summary = _read_job_summary(track_db, datetime.now(timezone.utc))
    return JSONResponse({
        "ok": True,
        "jobs": job_summary.to_dict(),
        "failed_jobs": list_failed_jobs(track_db, limit=20),
        "triage_counts": query_triage_counts(track_db, state_db),
        "workstation": read_state(cfg).to_dict(),
    })


def register(app) -> None:
    """Hängt die Routen dieses Bereichs an die App (Reihenfolge wie bisher)."""
    mount_router(app, router)
