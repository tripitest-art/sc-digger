"""Routen für Digest, Durchhören, Kaufliste, Quarantäne (Rejected) und Kuratoren."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...curator import candidates_file, curator_overview, read_candidates
from .. import stream_preview
from ..common import (
    _ReadOnlyTrackDB,
    _env,
    _extract_table_region,
    _query_int,
    _same_origin,
    mount_router,
    tasks_path,
)
from ..database import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    _connect_readonly,
    _table_exists,
    dismiss_download_retry,
    query_download_retries,
    query_rejected_tracks,
    query_store_items,
    query_watched_tracks,
)
from ..tasks import action_labels, read_task_state

router = APIRouter()


def _query_digest(*args, **kwargs):
    # Über app.query_digest auflösen, damit Monkeypatches auf sc_digger.web.app greifen.
    from .. import app as web_app

    return web_app.query_digest(*args, **kwargs)


@router.get("/api/digest")
def api_digest(request: Request):
    cfg = request.app.state.cfg
    params = request.query_params
    sort = params.get("sort") or None
    direction = (params.get("dir") or "asc").lower()
    result = _query_digest(
        cfg["state"]["db_path"],
        cfg["state"]["track_db_path"],
        inbox_dir=(cfg.raw.get("download") or {}).get("inbox_dir"),
        search=params.get("q") or "",
        status_filter=params.get("status") or "",
        download_kind=params.get("download_kind") or "",
        feedback=params.get("feedback") or "",
        sort=sort,
        descending=(direction == "desc"),
        limit=_query_int(params.get("limit"), DEFAULT_LIMIT),
        offset=_query_int(params.get("offset"), 0),
    )
    return JSONResponse(result.to_dict())


@router.get("/digest", response_class=HTMLResponse)
def digest_page(request: Request):
    cfg = request.app.state.cfg
    params = request.query_params
    filters = {
        "q": params.get("q") or "",
        "status": params.get("status") or "",
        "download_kind": params.get("download_kind") or "",
        "feedback": params.get("feedback") or "",
    }
    raw_limit = params.get("limit")
    limit_val = DEFAULT_LIMIT if raw_limit == "" else _query_int(raw_limit, DEFAULT_LIMIT)
    page_size = max(1, min(limit_val, MAX_LIMIT))
    offset = max(0, _query_int(params.get("offset"), 0))
    sort = params.get("sort") or None
    direction = (params.get("dir") or "asc").lower()
    descending = (direction == "desc")

    result = _query_digest(
        cfg["state"]["db_path"],
        cfg["state"]["track_db_path"],
        inbox_dir=(cfg.raw.get("download") or {}).get("inbox_dir"),
        search=filters["q"],
        status_filter=filters["status"],
        download_kind=filters["download_kind"],
        feedback=filters["feedback"],
        sort=sort,
        descending=descending,
        limit=page_size,
        offset=offset,
    )

    def page_url(new_offset: int) -> str:
        query = {key: value for key, value in filters.items() if value}
        query["limit"] = str(page_size)
        if sort:
            query["sort"] = sort
            query["dir"] = direction
        if new_offset > 0:
            query["offset"] = str(new_offset)
        return "/digest?" + urlencode(query)

    def sort_url(field: str) -> str:
        """Link zum Umschalten der Sortierung; Filter und Zeilenmenge bleiben erhalten."""
        query = {key: value for key, value in filters.items() if value}
        query["limit"] = str(page_size)
        query["sort"] = field
        if sort == field:
            query["dir"] = "desc" if direction == "asc" else "asc"
        else:
            query["dir"] = "asc"
        return "/digest?" + urlencode(query)

    total_pages = max(1, (result.total + page_size - 1) // page_size)
    template = _env.get_template("digest.html")
    content = template.render(
        items=result.items,
        total=result.total,
        page_size=page_size,
        page=offset // page_size + 1,
        total_pages=total_pages,
        filters=filters,
        current_sort=sort,
        current_dir=direction,
        sort_url=sort_url,
        prev_url=page_url(max(0, offset - page_size)) if offset > 0 else None,
        next_url=page_url(offset + page_size) if offset + page_size < result.total else None,
    )
    if request.headers.get("x-sc-digger-partial") == "1":
        return HTMLResponse(_extract_table_region(content))
    return HTMLResponse(content)


@router.get("/digest/durchhoeren", response_class=HTMLResponse)
def digest_durchhoeren(request: Request):
    cfg = request.app.state.cfg
    result = _query_digest(
        cfg["state"]["db_path"],
        cfg["state"]["track_db_path"],
        inbox_dir=(cfg.raw.get("download") or {}).get("inbox_dir"),
        status_filter="open",
        feedback="none",
        limit=MAX_LIMIT,
    )

    def _feld(it, name, default=None):
        # Einträge sind je nach Quelle dict oder Objekt.
        return it.get(name, default) if isinstance(it, dict) else getattr(it, name, default)

    preview_on = stream_preview.preview_enabled(cfg)
    items_data = []
    for it in result.items:
        if _feld(it, "feedback"):
            continue
        sc_id = _feld(it, "sc_id")
        url = _feld(it, "url")
        if not (isinstance(url, str) and url.lower().startswith(("http://", "https://"))):
            url = None
        items_data.append({
            "sc_id": sc_id,
            "artist": _feld(it, "artist"),
            "title": _feld(it, "title", ""),
            "url": url,
            "preview_url": f"/api/preview/sc/{sc_id}" if preview_on else None,
        })

    template = _env.get_template("durchhoeren.html")
    content = template.render(
        items=items_data,
        items_data=items_data,
        items_json=json.dumps(items_data).replace("</", "<\\/"),
        total=len(items_data),
        preview_on=preview_on,
        editor_available=bool(getattr(request.app.state, "editor_available", False)),
    )
    return HTMLResponse(content)


# Kaufempfehlungen aus store_items (Issue #338): dieselbe rein lesende Abfrage für
# JSON-API und Seite, Bewertungen laufen über das bestehende POST /api/feedback.
@router.get("/api/kaufliste")
def api_kaufliste(request: Request):
    params = request.query_params
    result = query_store_items(
        request.app.state.cfg["state"]["track_db_path"],
        search=params.get("q") or None,
        feedback=params.get("feedback") or None,
        limit=_query_int(params.get("limit"), DEFAULT_LIMIT),
        offset=_query_int(params.get("offset"), 0),
    )
    return JSONResponse(result.to_dict())


@router.get("/kaufliste", response_class=HTMLResponse)
def kaufliste_page(request: Request):
    cfg = request.app.state.cfg
    params = request.query_params
    filters = {
        "q": params.get("q") or "",
        "feedback": params.get("feedback") or "",
    }
    page_size = max(1, min(_query_int(params.get("limit"), DEFAULT_LIMIT), MAX_LIMIT))
    offset = max(0, _query_int(params.get("offset"), 0))
    result = query_store_items(
        cfg["state"]["track_db_path"],
        search=filters["q"] or None,
        feedback=filters["feedback"] or None,
        limit=page_size,
        offset=offset,
    )
    watched_items = query_watched_tracks(cfg["state"]["track_db_path"])
    watched_available_count = sum(1 for x in watched_items if x["is_available"])

    def page_url(new_offset: int) -> str:
        """Link auf eine andere Seite, aktive Filter bleiben erhalten."""
        query = {key: value for key, value in filters.items() if value}
        query["limit"] = str(page_size)
        if new_offset > 0:
            query["offset"] = str(new_offset)
        return "/kaufliste?" + urlencode(query)

    total_pages = max(1, (result.total + page_size - 1) // page_size)
    template = _env.get_template("kaufliste.html")
    return HTMLResponse(template.render(
        items=result.items,
        total=result.total,
        page_size=page_size,
        page=offset // page_size + 1,
        total_pages=total_pages,
        filters=filters,
        prev_url=page_url(max(0, offset - page_size)) if offset > 0 else None,
        next_url=page_url(offset + page_size) if offset + page_size < result.total else None,
        watched_items=watched_items,
        watched_available_count=watched_available_count,
    ))


# Quarantäne-Manager (Issue #341): dieselbe rein lesende Abfrage für JSON-API und Seite.
# Die Freigabe läuft über den Quarantäne-Pfad von State (wie Bot-Befehl /retry <id>),
# nicht über einen Download: der Track wird nur für den nächsten regulären Lauf frei.
@router.get("/api/rejected")
def api_rejected(request: Request):
    params = request.query_params
    return JSONResponse(query_rejected_tracks(
        request.app.state.cfg["state"]["db_path"],
        search=params.get("q") or None,
        limit=_query_int(params.get("limit"), DEFAULT_LIMIT),
        offset=_query_int(params.get("offset"), 0),
    ))


@router.get("/rejected", response_class=HTMLResponse)
def rejected_page(request: Request):
    params = request.query_params
    filters = {"q": params.get("q") or ""}
    page_size = max(1, min(_query_int(params.get("limit"), DEFAULT_LIMIT), MAX_LIMIT))
    offset = max(0, _query_int(params.get("offset"), 0))
    result = query_rejected_tracks(
        request.app.state.cfg["state"]["db_path"],
        search=filters["q"] or None,
        limit=page_size,
        offset=offset,
    )

    def page_url(new_offset: int) -> str:
        """Link auf eine andere Seite, aktive Filter bleiben erhalten."""
        query = {key: value for key, value in filters.items() if value}
        query["limit"] = str(page_size)
        if new_offset > 0:
            query["offset"] = str(new_offset)
        return "/rejected?" + urlencode(query)

    total_pages = max(1, (result["total"] + page_size - 1) // page_size)
    download_retries = query_download_retries(request.app.state.cfg["state"]["db_path"], limit=100)
    template = _env.get_template("rejected.html")
    return HTMLResponse(template.render(
        items=result["items"],
        total=result["total"],
        page_size=page_size,
        page=offset // page_size + 1,
        total_pages=total_pages,
        filters=filters,
        download_retries=download_retries,
        prev_url=page_url(max(0, offset - page_size)) if offset > 0 else None,
        next_url=(
            page_url(offset + page_size)
            if offset + page_size < result["total"] else None
        ),
    ))


@router.get("/api/download-retries")
def api_download_retries(request: Request):
    """Download-Retry-Warteschlange (``download_retries``) als JSON (rein lesend, #771)."""
    params = request.query_params
    return JSONResponse(query_download_retries(
        request.app.state.cfg["state"]["db_path"],
        limit=_query_int(params.get("limit"), DEFAULT_LIMIT),
        offset=_query_int(params.get("offset"), 0),
    ))


@router.post("/api/download-retries/{sc_id}/dismiss")
def api_dismiss_download_retry(request: Request, sc_id: int):
    """Verwirft einen Eintrag aus ``download_retries`` (CSRF-geschützt, #771)."""
    if not _same_origin(request):
        return JSONResponse({"ok": False, "error": "Ungültige Herkunft"}, status_code=403)
    state_cfg = request.app.state.cfg["state"]
    if dismiss_download_retry(
        state_cfg["db_path"],
        sc_id,
        track_db_path=state_cfg.get("track_db_path"),
    ):
        return JSONResponse({"ok": True, "sc_id": sc_id})
    return JSONResponse({"ok": False, "error": "Eintrag nicht gefunden"}, status_code=404)


@router.get("/api/kuratoren")
def api_kuratoren(request: Request):
    params = request.query_params
    min_tracks = _query_int(params.get("min_tracks"), 3)
    limit = _query_int(params.get("limit"), 30)
    track_db_path = request.app.state.cfg["state"]["track_db_path"]
    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "tracks"):
                entries = []
            else:
                entries = curator_overview(_ReadOnlyTrackDB(db), min_tracks=min_tracks, limit=limit)
    except (sqlite3.Error, OSError):
        entries = []
    return JSONResponse([
        {
            "artist": e.artist,
            "track_count": e.track_count,
            "rated_share": e.rated_share,
            "avg_bpm": e.avg_bpm,
        }
        for e in entries
    ])


@router.get("/api/kuratoren/kandidaten")
def api_kuratoren_kandidaten(request: Request):
    # Nur die gespeicherte Auswertung lesen; das Mining selbst läuft über das Wartungsgerüst.
    return JSONResponse(read_candidates(candidates_file(request.app.state.cfg)))


@router.get("/kuratoren", response_class=HTMLResponse)
def kuratoren_page(request: Request):
    cfg = request.app.state.cfg
    params = request.query_params
    min_tracks = _query_int(params.get("min_tracks"), 3)
    limit = _query_int(params.get("limit"), 30)
    track_db_path = cfg["state"]["track_db_path"]
    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "tracks"):
                entries = []
            else:
                entries = curator_overview(_ReadOnlyTrackDB(db), min_tracks=min_tracks, limit=limit)
    except (sqlite3.Error, OSError):
        entries = []
    template = _env.get_template("kuratoren.html")
    return HTMLResponse(template.render(
        entries=entries,
        min_tracks=min_tracks,
        limit=limit,
        mining=read_candidates(candidates_file(cfg)),
        mining_state=read_task_state(tasks_path(cfg), "curator-mining"),
        mining_label=action_labels().get("curator-mining", "Kuratoren-Mining starten"),
    ))


def register(app) -> None:
    """Hängt die Routen dieses Bereichs an die App (Reihenfolge wie bisher)."""
    mount_router(app, router)
