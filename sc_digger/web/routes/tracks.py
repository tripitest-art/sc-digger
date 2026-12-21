"""Routen für den Track-Explorer, Audio-Vorhören und die Duplikat-Ansicht."""
from __future__ import annotations

import json
import logging
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode


log = logging.getLogger(__name__)

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool

from ...db import TrackDB, log_activity
from ...recommender import RecommendMode
from ...tags import normalize_tag
from ..audio import resolve_playable_path
from .. import waveform as waveform_module
from ..common import (
    _audio_response,
    _connect_readonly,
    _playable_roots,
    _query_bool,
    _query_float,
    _query_int,
    _render,
    _require_json_content_type,
    _same_origin,
    _table_exists,
    mount_router,
)
from ..duplicates_cache import DuplicateResult, cache_path_for, cached_duplicate_groups
from ..database import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    _parse_cues,
    list_failed_jobs,
    query_duplicate_groups,
    query_next_tracks,
    query_similar_tracks,
    query_tracks,
    query_triage_counts,
    taste_model_info,
)
from ..inbox_cleanup import list_inbox_duplicates, move_inbox_duplicates
from ..status import _read_job_summary
from ..workstation import read_state as read_workstation_state

router = APIRouter()

FILTER_LABELS: dict[str, str] = {
    "q": "Suche",
    "status": "Status",
    "quality": "Qualität",
    "key_camelot": "Key",
    "bpm_min": "BPM ab",
    "bpm_max": "BPM bis",
    "adopted": "Übernahme",
    "breakdown_max": "Max. Breakdown %",
    "taste_min": "Min. Geschmack",
    "tag": "Tag",
    "since": "seit",
}


def match_url(key_camelot: str | None, bpm: float | int | None) -> str | None:
    """Erzeugt den Link zum Harmonic Mix Finder (`/mix?key=...&bpm=...`) für einen Track.

    - Ist `key_camelot` leer/`None` oder kein gültiger String nach `.strip()`, oder ist `bpm`
      `None` bzw. `<= 0`, wird `None` zurückgegeben.
    - Sonst wird `"/mix?" + urlencode({"key": key_camelot.strip().upper(), "bpm": f"{float(bpm):g}"})`
      zurückgegeben (z. B. `"/mix?key=8A&bpm=155"` oder `"/mix?key=8A&bpm=155.5"`).
    """
    if not key_camelot or not isinstance(key_camelot, str):
        return None
    cleaned_key = key_camelot.strip().upper()
    if not cleaned_key:
        return None
    if bpm is None or isinstance(bpm, bool):
        return None
    try:
        val_bpm = float(bpm)
    except (ValueError, TypeError):
        return None
    if math.isnan(val_bpm) or math.isinf(val_bpm) or val_bpm <= 0:
        return None
    return "/mix?" + urlencode({"key": cleaned_key, "bpm": f"{val_bpm:g}"})


def active_filter_chips(
    filters: dict[str, str],
    *,
    limit: int,
    sort: str | None = None,
    direction: str = "asc",
) -> list[dict[str, str]]:
    """Ein Eintrag je Filter mit nicht leerem Wert, in der Reihenfolge von `filters`:
    {"key": <Filterschlüssel>, "label": <deutsche Bezeichnung>, "value": <Wert>,
     "remove_url": <"/tracks?" + urlencode(...) ohne diesen Filter, mit limit, mit sort/dir falls sort gesetzt>}.
    Leere Filter ergeben []. Wirft nicht."""
    try:
        chips: list[dict[str, str]] = []
        if not filters:
            return chips
        active = {k: v for k, v in filters.items() if v is not None and str(v) != ""}
        for key, val in active.items():
            query: dict[str, str] = {
                k: str(v)
                for k, v in active.items()
                if k != key
            }
            query["limit"] = str(limit)
            if sort:
                query["sort"] = str(sort)
                query["dir"] = str(direction)
            remove_url = "/tracks?" + urlencode(query)
            chips.append({
                "key": key,
                "label": FILTER_LABELS.get(key, key),
                "value": str(val),
                "remove_url": remove_url,
            })
        return chips
    except Exception:
        return []


@router.get("/api/tracks")
def api_tracks(request: Request):
    cfg = request.app.state.cfg
    params = request.query_params
    sort = params.get("sort") or None
    direction = (params.get("dir") or "asc").lower()
    result = query_tracks(
        cfg["state"]["track_db_path"],
        status=params.get("status") or None,
        triage=params.get("triage") or None,
        search=params.get("q") or None,
        tag=params.get("tag") or None,
        bpm_min=_query_float(params.get("bpm_min")),
        bpm_max=_query_float(params.get("bpm_max")),
        key_camelot=params.get("key_camelot") or None,
        quality_status=params.get("quality") or None,
        adopted=_query_bool(params.get("adopted")),
        breakdown_ratio_max=_query_float(params.get("breakdown_max")),
        taste_min=_query_float(params.get("taste_min")),
        sort=sort,
        descending=(direction == "desc"),
        limit=_query_int(params.get("limit"), DEFAULT_LIMIT),
        offset=_query_int(params.get("offset"), 0),
        duplicate_cache_path=cache_path_for(cfg["state"]["db_path"]),
    )
    return JSONResponse(result.to_dict())


# Schnellsuche mit direkten Track-Treffern (Issue #678)
@router.get("/api/search")
def api_search(request: Request) -> JSONResponse:
    """Schnellsuche nach Tracks über artist/title (Issue #678).

    Liefert höchstens 5 Treffer als {"tracks": [{"label": "<Artist> – <Titel>", "href": "<Ziel>"}]}.
    Bei weniger als zwei Zeichen oder keinem Treffer: {"tracks": []}.
    """
    raw_q = request.query_params.get("q") or ""
    q = raw_q.strip()
    if len(q) < 2:
        return JSONResponse({"tracks": []})

    cfg = request.app.state.cfg
    result = query_tracks(
        cfg["state"]["track_db_path"],
        search=q,
        limit=5,
    )

    tracks: list[dict[str, str]] = []
    for item in result.items[:5]:
        artist = str(item.get("artist") or "").strip()
        title = str(item.get("title") or "").strip()
        if artist and title:
            label = f"{artist} \u2013 {title}"
        else:
            label = artist or title
        sc_id = item.get("sc_id")
        if sc_id is not None:
            href = f"/track/sc/{sc_id}"
        else:
            search_text = f"{artist} {title}".strip() if (artist and title) else (artist or title)
            href = f"/tracks?{urlencode({'q': search_text})}"
        tracks.append({"label": label, "href": href})

    return JSONResponse({"tracks": tracks})


# Klangliche Ähnlichkeitssuche im Track-Explorer (Issue #493)
@router.get("/api/tracks/{track_id}/similar")
def api_track_similar(request: Request, track_id: int):
    raw_top_n = request.query_params.get("top_n")
    top_n = _query_int(raw_top_n, 5)
    top_n = min(max(top_n, 1), 20)
    track_db_path = request.app.state.cfg["state"]["track_db_path"]
    result = query_similar_tracks(track_db_path, track_id, top_n=top_n)
    if result is None:
        return JSONResponse({"detail": "Track nicht gefunden"}, status_code=404)
    return JSONResponse(result)


# Next-Track-Recommender in 4 DJ-Modi (Issue #841)
@router.get("/api/tracks/{track_id}/next")
def api_track_next(request: Request, track_id: int):
    params = request.query_params
    raw_mode = params.get("mode") or RecommendMode.KEEP_VIBE.value
    try:
        resolved_mode = RecommendMode(raw_mode.strip().lower())
    except ValueError:
        return JSONResponse({"detail": f"Ungültiger Modus: {raw_mode}"}, status_code=400)

    limit = min(max(_query_int(params.get("limit"), 10), 1), 50)
    exclude_ids: list[int] = []
    for raw_ex in params.getlist("exclude"):
        for part in raw_ex.split(","):
            token = part.strip()
            if not token:
                continue
            try:
                exclude_ids.append(int(token))
            except ValueError:
                return JSONResponse({"detail": f"Ungültige exclude-ID: {token}"}, status_code=400)

    track_db_path = request.app.state.cfg["state"]["track_db_path"]
    result = query_next_tracks(
        track_db_path,
        track_id,
        mode=resolved_mode.value,
        limit=limit,
        exclude_ids=exclude_ids,
    )
    if result is None:
        return JSONResponse({"detail": "Track nicht gefunden"}, status_code=404)
    return JSONResponse(result)


# Vorhören im Track-Explorer (Issue #350): liefert die lokale Datei aus Inbox oder
# Sammlung, nur lesend und nur innerhalb der konfigurierten Wurzeln. Range-Requests
# erlauben das Springen im Track, ohne die Datei komplett zu laden.
@router.get("/api/audio/{track_id}")
def api_audio(request: Request, track_id: int):
    cfg = request.app.state.cfg
    track_path: str | None = None
    try:
        with closing(_connect_readonly(cfg["state"]["track_db_path"])) as db:
            if _table_exists(db, "tracks"):
                row = db.execute("SELECT path FROM tracks WHERE id = ?", (track_id,)).fetchone()
                if row is not None:
                    track_path = row["path"]
    except sqlite3.Error:
        track_path = None
    if not track_path:
        return PlainTextResponse("Track nicht gefunden", status_code=404)
    return _audio_response(request, track_path, cfg)


@router.get("/api/audio/{track_id}/waveform")
async def api_audio_waveform(request: Request, track_id: int):
    """Normalisierte Waveform-Peaks + erkannte Cue-Punkte für den Sticky-Player (Slice 2)."""
    cfg = request.app.state.cfg
    track_path: str | None = None
    raw_cues: str | None = None
    db_duration: float | None = None
    try:
        with closing(_connect_readonly(cfg["state"]["track_db_path"])) as db:
            if _table_exists(db, "tracks"):
                cols = {r["name"] for r in db.execute("PRAGMA table_info(tracks)").fetchall()}
                cues_col = "rb_cues" if "rb_cues" in cols else "NULL AS rb_cues"
                dur_col = "duration" if "duration" in cols else "NULL AS duration"
                row = db.execute(
                    f"SELECT path, {cues_col}, {dur_col} FROM tracks WHERE id = ?",
                    (track_id,),
                ).fetchone()
                if row is not None:
                    track_path = row["path"]
                    raw_cues = row["rb_cues"]
                    db_duration = row["duration"]
    except sqlite3.Error:
        track_path = None

    if not track_path:
        return JSONResponse({"ok": False, "error": "Track nicht gefunden"}, status_code=404)

    resolved = resolve_playable_path(track_path, _playable_roots(cfg))
    if resolved is None:
        return JSONResponse({"ok": False, "error": "Track nicht gefunden"}, status_code=404)

    bins = waveform_module.clamp_bins(_query_int(request.query_params.get("bins"), waveform_module.DEFAULT_BINS))
    cache_dir = waveform_module.cache_dir_for(cfg["state"]["db_path"])
    result = await run_in_threadpool(
        waveform_module.get_or_build_waveform,
        resolved,
        cache_dir,
        track_id,
        bins=bins,
    )
    if result is None:
        return JSONResponse({"ok": False, "error": "Waveform nicht verfügbar"}, status_code=404)

    duration_s = float(db_duration) if db_duration is not None else result.get("duration_s")
    return JSONResponse(
        {
            "ok": True,
            "track_id": track_id,
            "bins": result["bins"],
            "duration_s": duration_s,
            "peaks": result["peaks"],
            "cues": _parse_cues(raw_cues),
        },
        headers={"Cache-Control": "private, max-age=3600"},
    )


# Freie Tags im Track-Explorer setzen (Issue #675)
@router.post("/api/tracks/{track_id}/tags")
async def api_track_add_tag(request: Request, track_id: int):
    """Fügt dem Track einen freien Tag hinzu (Issue #675).

    Idempotent. 403 bei falscher Herkunft (_same_origin), 400 bei ungültigem JSON oder
    ungültigem Tag (normalize_tag), 404 wenn Track nicht existiert.
    Gibt 200 {"tag": <norm>, "tags": [...]} zurück.
    """
    if not _same_origin(request):
        return JSONResponse({"error": "Ungültige Herkunft"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict) or "tag" not in payload:
        return JSONResponse({"error": "Tag fehlt"}, status_code=400)
    raw_tag = payload["tag"]
    try:
        norm_tag = normalize_tag(raw_tag)
    except ValueError:
        # Feste Meldung statt str(exc): kein Ausnahmetext nach außen (CodeQL: Information exposure).
        log.warning("Tag abgelehnt (track_id=%s)", track_id)
        return JSONResponse(
            {"error": "Tag unbrauchbar: er ist leer, länger als 40 Zeichen oder enthält unerlaubte Zeichen"},
            status_code=400,
        )

    cfg = request.app.state.cfg
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        track = db.get_track_by_id(track_id)
        if track is None:
            return JSONResponse({"error": "Track nicht gefunden"}, status_code=404)
        db.add_track_tag(track_id, norm_tag)
        log_activity(db.db, "web", "tag", sc_id=track.sc_id, detail=norm_tag)
        db.db.commit()
        tags = db.get_track_tags(track_id)
    return JSONResponse({"tag": norm_tag, "tags": tags})


# DJ-Ansicht auf dieselben rein lesenden Abfragen (Teil 2 des Dashboards): Filter-Formular
# und Treffertabelle serverseitig gerendert, Paginierung über offset.
@router.get("/tracks", response_class=HTMLResponse)
def tracks_page(request: Request):
    cfg = request.app.state.cfg
    params = request.query_params
    filters = {
        "q": params.get("q") or "",
        "status": params.get("status") or "",
        "triage": params.get("triage") or "",
        "quality": params.get("quality") or "",
        "key_camelot": params.get("key_camelot") or "",
        "bpm_min": params.get("bpm_min") or "",
        "bpm_max": params.get("bpm_max") or "",
        "adopted": params.get("adopted") or "",
        "breakdown_max": params.get("breakdown_max") or "",
        "taste_min": params.get("taste_min") or "",
        "tag": params.get("tag") or "",
        "since": params.get("since") or "",
    }
    raw_limit = params.get("limit")
    limit_val = DEFAULT_LIMIT if raw_limit == "" else _query_int(raw_limit, DEFAULT_LIMIT)
    page_size = max(1, min(limit_val, MAX_LIMIT))
    offset = max(0, _query_int(params.get("offset"), 0))
    sort = params.get("sort") or None
    direction = (params.get("dir") or "asc").lower()
    descending = (direction == "desc")

    result = query_tracks(
        cfg["state"]["track_db_path"],
        status=filters["status"] or None,
        triage=filters["triage"] or None,
        search=filters["q"] or None,
        tag=filters["tag"] or None,
        bpm_min=_query_float(filters["bpm_min"]),
        bpm_max=_query_float(filters["bpm_max"]),
        key_camelot=filters["key_camelot"] or None,
        quality_status=filters["quality"] or None,
        adopted=_query_bool(filters["adopted"]),
        breakdown_ratio_max=_query_float(filters["breakdown_max"]),
        taste_min=_query_float(filters["taste_min"]),
        since=filters["since"] or None,
        sort=sort,
        descending=descending,
        limit=page_size,
        offset=offset,
        duplicate_cache_path=cache_path_for(cfg["state"]["db_path"]),
    )

    # Nur Zeilen mit vorhandener lokaler Datei bekommen einen Abspiel-Knopf.
    roots = _playable_roots(cfg)
    for item in result.items:
        item["playable"] = (
            resolve_playable_path(str(item.get("path") or ""), roots) is not None
        )

    def page_url(new_offset: int) -> str:
        """Link auf eine andere Seite, aktive Filter bleiben erhalten."""
        query = {key: value for key, value in filters.items() if value}
        query["limit"] = str(page_size)
        if sort:
            query["sort"] = sort
            query["dir"] = direction
        if new_offset > 0:
            query["offset"] = str(new_offset)
        return "/tracks?" + urlencode(query)

    def sort_url(field: str) -> str:
        """Link zum Umschalten der Sortierung; Filter und Zeilenmenge bleiben erhalten."""
        query = {key: value for key, value in filters.items() if value}
        query["limit"] = str(page_size)
        query["sort"] = field
        if sort == field:
            query["dir"] = "desc" if direction == "asc" else "asc"
        else:
            query["dir"] = "asc"
        return "/tracks?" + urlencode(query)

    total_pages = max(1, (result.total + page_size - 1) // page_size)
    filter_chips = active_filter_chips(
        {k: v for k, v in filters.items() if k != "triage"},
        limit=page_size,
        sort=sort,
        direction=direction,
    )

    triage_counts = query_triage_counts(
        cfg["state"]["track_db_path"],
        cfg["state"].get("db_path"),
    )
    pipeline_jobs = _read_job_summary(cfg["state"]["track_db_path"], datetime.now(timezone.utc))
    failed_jobs = list_failed_jobs(cfg["state"]["track_db_path"], limit=10)
    workstation_state = read_workstation_state(cfg)

    return _render(
        "tracks.html",
        tracks=result.items,
        total=result.total,
        page_size=page_size,
        page=offset // page_size + 1,
        total_pages=total_pages,
        filters=filters,
        filter_chips=filter_chips,
        triage_counts=triage_counts,
        pipeline_jobs=pipeline_jobs,
        failed_jobs=failed_jobs,
        workstation_state=workstation_state,
        taste_info=taste_model_info(cfg["state"]["track_db_path"]),
        current_sort=sort,
        current_dir=direction,
        sort_url=sort_url,
        prev_url=page_url(max(0, offset - page_size)) if offset > 0 else None,
        next_url=page_url(offset + page_size) if offset + page_size < result.total else None,
        match_url=match_url,
    )


# Duplikat-Kandidaten-Ansicht (Issue #468): Gruppen gleicher Aufnahmen per Chromaprint-Fingerprint.
def _duplicate_result(request: Request) -> DuplicateResult:
    """Gruppen aus dem Zwischenspeicher neben der State-DB (Issue #734); rechnet nur bei Bedarf neu."""
    state = request.app.state.cfg["state"]
    return cached_duplicate_groups(state["track_db_path"], cache_path_for(state["db_path"]))


@router.get("/api/duplicates")
def api_duplicates(request: Request) -> JSONResponse:
    """Gibt `{"ok": True, "total_groups", "groups", "computed_at", "stale"}` zurück (HTTP Basic Auth, rein lesend)."""
    res = _duplicate_result(request)
    return JSONResponse({
        "ok": True,
        "total_groups": len(res.groups),
        "groups": res.groups,
        "computed_at": res.computed_at,
        "stale": res.stale,
    })


@router.get("/duplicates", response_class=HTMLResponse)
def duplicates_page(request: Request) -> HTMLResponse:
    """Rendert `duplicates.html` mit `groups`, `total_groups`, `computed_at` und `stale` (HTTP Basic Auth, rein lesend)."""
    res = _duplicate_result(request)
    return _render(
        "duplicates.html",
        groups=res.groups,
        total_groups=len(res.groups),
        computed_at=res.computed_at,
        stale=res.stale,
    )


# Inbox-Dubletten derselben SoundCloud-ID (Issue #501): ansehen und überzählige Dateien
# nach _rejected/duplicate/ verschieben. Rein lesend: GET /api/inbox-duplicates.
# Verschieben: POST /api/inbox-duplicates/move.
@router.get("/api/inbox-duplicates")
def api_inbox_duplicates(request: Request):
    inbox_dir = request.app.state.cfg["download"]["inbox_dir"]
    return JSONResponse(list_inbox_duplicates(inbox_dir))


@router.post("/api/inbox-duplicates/move")
async def api_inbox_duplicates_move(request: Request):
    ct_err = _require_json_content_type(request, allow_empty_body=True)
    if ct_err is not None:
        return ct_err
    raw = await request.body()
    payload = {}
    if raw.strip():
        try:
            payload = json.loads(raw)
        except Exception:
            return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)

    cfg = request.app.state.cfg
    lock_dir = Path(cfg["state"]["db_path"]).parent
    sc_id = payload.get("soundcloud_id") if payload else None
    status, body = await run_in_threadpool(
        move_inbox_duplicates,
        cfg["download"]["inbox_dir"],
        lock_dir,
        soundcloud_id=sc_id,
    )
    return JSONResponse(body, status_code=status)


def register(app) -> None:
    """Hängt die Routen dieses Bereichs an die App (Reihenfolge wie bisher)."""
    mount_router(app, router)
