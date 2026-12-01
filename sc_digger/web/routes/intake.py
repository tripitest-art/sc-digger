"""Routen für Intake, URL-Scanner, Retry, Feedback und Match-Override."""
from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from ...db import FEEDBACK_VALUES, TrackDB
from ...redact import redact
from ..common import (
    _SCAN_NOT_TRACK_OR_PLAYLIST,
    _ScanLinkError,
    _UPLOAD_OVERHEAD_BYTES,
    _env,
    _same_origin,
    mount_router,
)
from ..database import retry_quarantined_track, save_match_override, save_track_feedback

log = logging.getLogger(__name__)

router = APIRouter()

# Die drei Namen unten werden zur Laufzeit aus ``sc_digger.web.app`` geholt, nicht beim Import:
# `tests/acceptance/test_issue_257.py` patched `app.SoundCloudClient` und ruft `app._scan_url`,
# `tests/acceptance/test_issue_429.py` patched `app.process_uploaded_audio`. Beide hängen am
# Namensraum dieses App-Moduls; ein direkter Import würde sie still entwerten und wäre nach
# AGENTS.md nur mit Freigabe von Stephan (`freigabe-geschützt`) erlaubt.


def _scan_url(*args, **kwargs):
    # Über app._scan_url auflösen, damit Monkeypatches auf sc_digger.web.app greifen.
    from .. import app as web_app

    return web_app._scan_url(*args, **kwargs)


def _process_uploaded_audio(*args, **kwargs):
    # Über app.process_uploaded_audio auflösen, damit Monkeypatches auf sc_digger.web.app greifen.
    from .. import app as web_app

    return web_app.process_uploaded_audio(*args, **kwargs)


def _max_upload_bytes() -> int:
    # Über app.MAX_UPLOAD_BYTES auflösen, damit Monkeypatches auf sc_digger.web.app greifen.
    from .. import app as web_app

    return web_app.MAX_UPLOAD_BYTES


@router.post("/api/check-url")
async def api_check_url(request: Request):
    # On-Demand-URL-Scanner (Issue #231): beliebiger SoundCloud-Link -> Trefferliste als JSON.
    # Origin-Prüfung wie bei den übrigen POST-Routen, obwohl hier nichts geschrieben wird.
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "Ungültige Herkunft"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)
    url = str(payload.get("url") or "").strip()
    if not url:
        return JSONResponse(
            {"ok": False, "error": "Kein SoundCloud-Link angegeben"}, status_code=400
        )
    try:
        # Threadpool: _scan_url macht mehrere blockierende Netzwerkaufrufe, die sonst die
        # Event-Loop (und damit die ganze App) anhalten.
        result = await run_in_threadpool(_scan_url, request.app.state.cfg, url)
    except _ScanLinkError:
        return JSONResponse(
            {"ok": False, "error": _SCAN_NOT_TRACK_OR_PLAYLIST}, status_code=422
        )
    except Exception as exc:  # SoundCloud-Fehler, Netz, Client-ID: feste Meldung (Regel 7);
        # Ausnahmetexte enthalten URLs und gehören nur geschwärzt ins Log.
        log.warning("URL-Scanner fehlgeschlagen: %s", redact(exc))
        return JSONResponse(
            {"ok": False, "error": "SoundCloud-Abfrage fehlgeschlagen"}, status_code=502
        )
    return JSONResponse({"ok": True, **result})


@router.post("/api/retry")
async def api_retry(request: Request):
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "Ungültige Herkunft"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)
    track_id = payload.get("track_id")
    if track_id is None or isinstance(track_id, bool):
        return JSONResponse(
            {"ok": False, "error": "track_id muss eine Zahl sein"}, status_code=400
        )
    try:
        track_id_int = int(track_id)
    except (TypeError, ValueError):
        return JSONResponse(
            {"ok": False, "error": "track_id muss eine Zahl sein"}, status_code=400
        )
    if retry_quarantined_track(
        request.app.state.cfg["state"]["db_path"],
        track_id_int,
        track_db_path=request.app.state.cfg["state"].get("track_db_path"),
    ):
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "Track nicht in Quarantäne"})


# Interaktive Bewertung aus dem Web (Issue #229): derselbe Speicherpfad wie die
# Telegram-Buttons (bot.py), damit Digest-Historie, /mix und Statistik dasselbe Feedback
# sehen. Origin-Prüfung wie beim Konfigeditor, weil die Route schreibt (CSRF).
@router.post("/api/feedback")
async def api_feedback(request: Request):
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "Ungültige Herkunft"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)
    value = payload.get("value")
    sc_id = payload.get("sc_id")
    if value not in FEEDBACK_VALUES or isinstance(sc_id, bool):
        return JSONResponse(
            {"ok": False, "error": "value muss like/dislike/later sein, sc_id eine Zahl"},
            status_code=400,
        )
    try:
        sc_id_int = int(sc_id)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Ungültige sc_id"}, status_code=400)
    if not save_track_feedback(request.app.state.cfg["state"]["track_db_path"], sc_id_int, str(value)):
        return JSONResponse(
            {"ok": False, "sc_id": sc_id_int, "value": str(value)}, status_code=500
        )
    return JSONResponse({"ok": True, "sc_id": sc_id_int, "value": str(value)})


# Matcher-Korrektur aus dem Web-Dashboard (Issue #498): schreibt dieselbe
# Tabelle match_overrides wie die Telegram-Befehle /is_duplicate und /not_duplicate.
# Origin-Prüfung wie beim Feedback (CSRF-Schutz).
@router.post("/api/match-override")
async def api_match_override(request: Request):
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "Ungültige Herkunft"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)
    sc_id = payload.get("sc_id")
    override_type = payload.get("override_type")
    if (
        override_type not in ("already_in_collection", "not_duplicate", "clear")
        or isinstance(sc_id, bool)
        or not isinstance(sc_id, int)
    ):
        return JSONResponse(
            {"ok": False, "error": "Ungültige Parameter"},
            status_code=400,
        )
    if not save_match_override(
        request.app.state.cfg["state"]["track_db_path"], sc_id, str(override_type)
    ):
        return JSONResponse(
            {"ok": False, "sc_id": sc_id, "override_type": override_type},
            status_code=500,
        )
    return JSONResponse({"ok": True, "sc_id": sc_id, "override_type": override_type})


# Datei-Upload in den Eingangsordner (Issue #230, Gate-Assistent): Stephan legt Dateien
# ab, die er nach einem Gate (Hypeddit, Droploud, …) selbst am PC geholt hat. Der Upload
# umgeht das Gate nicht, er ersetzt nur das Kopieren in den Eingangsordner; die Prüfung
# läuft danach wie beim täglichen Lauf über main.finish_file. Origin-Prüfung wie beim
# Feedback, weil die Route schreibt (CSRF).
@router.get("/intake", response_class=HTMLResponse)
def intake_page(request: Request):
    template = _env.get_template("intake.html")
    return HTMLResponse(template.render(
        results=None,
        summary=None,
        ok=None,
    ))


@router.post("/api/upload-intake")
async def api_upload_intake(request: Request):
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "Ungültige Herkunft"}, status_code=403)
    # Vor dem Einlesen prüfen: request.form() spoolt den ganzen Body in eine Temp-Datei.
    # Der Header allein ist nicht verlässlich (fehlt bei Chunked), darum zählt
    # process_uploaded_audio beim Kopieren noch einmal mit.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_bytes = int(declared)
        except ValueError:
            return JSONResponse({"ok": False, "error": "Ungültige Content-Length"}, status_code=400)
        if declared_bytes > _max_upload_bytes() + _UPLOAD_OVERHEAD_BYTES:
            return JSONResponse(
                {"ok": False, "error": "Datei zu groß"}, status_code=413
            )
    try:
        form = await request.form()
    except Exception:
        return JSONResponse({"ok": False, "error": "Kein Multipart-Formular"}, status_code=400)

    # Nimmt mehrere Dateien im wiederholten Feld "files" entgegen; das alte Einzelfeld "file"
    # bleibt gültig.
    uploads: list[Any] = []
    for key, value in form.multi_items():
        if key in ("files", "file") and hasattr(value, "file"):
            uploads.append(value)

    if not uploads:
        return JSONResponse(
            {"ok": False, "error": "Feld 'file' mit einer Audiodatei fehlt"}, status_code=400
        )

    # Prüfung vor der Verarbeitung: Summe der Dateigrößen darf MAX_UPLOAD_BYTES nicht überschreiten
    total_bytes = 0
    for u in uploads:
        sz = getattr(u, "size", None)
        if sz is None and hasattr(u.file, "seek") and hasattr(u.file, "tell"):
            try:
                pos = u.file.tell()
                u.file.seek(0, 2)
                sz = u.file.tell()
                u.file.seek(pos)
            except Exception:
                sz = 0
        total_bytes += (sz or 0)

    if total_bytes > _max_upload_bytes():
        return JSONResponse(
            {"ok": False, "error": "Summe der Dateien übersteigt Grenze"}, status_code=413
        )

    # Reihenfolge: in der Reihenfolge der Anfrage, nacheinander im Threadpool
    results = []
    for u in uploads:
        res = await run_in_threadpool(
            _process_uploaded_audio, u.file, u.filename or "", request.app.state.cfg
        )
        results.append(res)

    results_dicts = [asdict(r) for r in results]
    ok_count = sum(1 for r in results if r.ok)
    rej_count = sum(1 for r in results if not r.ok and r.status == "rejected")
    err_count = sum(1 for r in results if not r.ok and r.status != "rejected")

    all_ok = (ok_count == len(results)) and len(results) > 0
    summary = {"ok": ok_count, "rejected": rej_count, "error": err_count}

    # Gate-Upload aus der Digest-Zeile (#664): Die Marke „erledigt" gibt es nur, wenn
    # wirklich alles eingeordnet wurde; sonst bleibt das Gate offen und der Nutzer sieht
    # den Fehler. Ein Fehler beim Markieren darf den bereits eingeordneten Upload nicht
    # kippen, die Datei liegt dann schon in der Inbox.
    sc_id_raw = form.get("sc_id")
    sc_id_text = sc_id_raw.strip() if isinstance(sc_id_raw, str) else ""
    gate_done = False
    if all_ok and sc_id_text.isdigit():
        try:
            with TrackDB(request.app.state.cfg["state"]["track_db_path"]) as db:
                db.mark_gate_item_done(int(sc_id_text), True)
            gate_done = True
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Gate %s nach Upload nicht als erledigt markiert: %s", sc_id_text, redact(str(exc))
            )

    if all_ok:
        status_code = 200
    elif ok_count > 0:
        status_code = 207
    elif any(r.status == "too_large" for r in results) and (len(results) == 1 or all(r.status == "too_large" for r in results)):
        status_code = 413
    else:
        status_code = 422

    # HTML-Fallback für Formularabsendung ohne JavaScript
    if request.headers.get("sec-fetch-dest") == "document":
        template = _env.get_template("intake.html")
        return HTMLResponse(
            template.render(
                results=results_dicts,
                summary=summary,
                ok=all_ok,
            ),
            status_code=status_code,
        )

    response_data: dict[str, Any] = {
        "ok": all_ok,
        "results": results_dicts,
        "summary": summary,
    }
    if gate_done:
        response_data["gate_done"] = True
    # Abwärtskompatibilität für alte Tests und Einzelaufrufe
    if results_dicts:
        first = results_dicts[0]
        response_data["filename"] = first.get("filename")
        response_data["status"] = first.get("status")
        response_data["message"] = first.get("message")
        response_data["dest_path"] = first.get("dest_path")
        response_data["bpm"] = first.get("bpm")
        response_data["key_camelot"] = first.get("key_camelot")

    return JSONResponse(response_data, status_code=status_code)


def register(app) -> None:
    """Hängt die Routen dieses Bereichs an die App (Reihenfolge wie bisher)."""
    mount_router(app, router)
