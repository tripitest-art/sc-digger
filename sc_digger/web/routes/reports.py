"""Routen für Smartlists, Statistik, Sammlungs-Audit und Glossar."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)

from ...stats import calculate_stats, weekly_digest_text
from ..audit_page import read_last_report
from ..common import _env, mount_router, tasks_path
from ..glossary import GLOSSAR, STATUS_BADGES
from ..smartlist_page import collect_smartlists, smartlist_m3u8, tracks_for_smartlist
from ..statistik import (
    BPM_BAENDER,
    collect_laeufe,
    collect_statistics,
    collect_verlauf,
    collect_verteilungen,
)
from ..status import change_badge
from ..tasks import action_labels, read_task_state

router = APIRouter()


def _audit_report_path(cfg) -> Path:
    return Path(cfg["state"]["db_path"]).parent / "audit-report.html"


@router.get("/smartlists", response_class=HTMLResponse)
def smartlists_page(request: Request):
    track_db_path = request.app.state.cfg["state"]["track_db_path"]
    rows = collect_smartlists(track_db_path)
    template = _env.get_template("smartlists.html")
    return HTMLResponse(template.render(rows=rows))


@router.get("/api/smartlists")
def api_smartlists(request: Request):
    track_db_path = request.app.state.cfg["state"]["track_db_path"]
    rows = collect_smartlists(track_db_path)
    return JSONResponse([
        {
            "name": r.name,
            "rule_count": r.rule_count,
            "match_count": r.match_count,
        }
        for r in rows
    ])


@router.get("/smartlists/{name}.m3u8")
def smartlist_m3u8_export(name: str, request: Request):
    track_db_path = request.app.state.cfg["state"]["track_db_path"]
    tracks = tracks_for_smartlist(track_db_path, name)
    if tracks is None:
        return PlainTextResponse("Smartlist nicht gefunden", status_code=404)
    content = smartlist_m3u8(tracks)
    return Response(content=content, media_type="audio/x-mpegurl")


_BPM_LIMITS: dict[str, tuple[float | None, float | None]] = {
    band: (lo, hi) for band, lo, hi in BPM_BAENDER
}


def _tracks_url(
    seit: str,
    *,
    band: str | None = None,
    key_camelot: str | None = None,
    quality: str | None = None,
    status: str | None = None,
    q: str | None = None,
    tag: str | None = None,
) -> str:
    """Baut einen Explorer-Link mit Zeitfenster `since` und optionalen Zusatzfiltern."""
    query: dict[str, str] = {"since": seit}
    if status:
        query["status"] = status
    if quality:
        query["quality"] = quality
    if key_camelot:
        query["key_camelot"] = key_camelot
    if band and band in _BPM_LIMITS:
        lo, hi = _BPM_LIMITS[band]
        if lo is not None:
            query["bpm_min"] = f"{lo:g}"
        if hi is not None:
            query["bpm_max"] = f"{hi - 0.1:g}"
    if q:
        query["q"] = q
    if tag:
        query["tag"] = tag
    return "/tracks?" + urlencode(query)


@router.get("/statistik", response_class=HTMLResponse)
def statistik_page(request: Request):
    raw_days = request.query_params.get("days")
    if raw_days is None or raw_days == "":
        days = 7
    else:
        try:
            days = int(raw_days)
        except (ValueError, TypeError):
            days = -1

    resolution = request.query_params.get("resolution") or "tag"
    if resolution not in ("tag", "woche"):
        resolution = "tag"
    sort_by = request.query_params.get("sort") or "tracks"
    if sort_by not in ("tracks", "name"):
        sort_by = "tracks"
    sort_dir = request.query_params.get("dir") or "desc"
    if sort_dir not in ("asc", "desc"):
        sort_dir = "desc"

    cfg = request.app.state.cfg
    track_db_path = cfg["state"]["track_db_path"]
    state_db_path = cfg["state"]["db_path"]
    try:
        daten = collect_statistics(track_db_path, state_db_path, days=days)
    except ValueError:
        return PlainTextResponse(
            "Zeitfenster muss zwischen 1 und 365 Tagen liegen.",
            status_code=400,
        )

    jetzt = datetime.now()
    verlauf = collect_verlauf(
        track_db_path, state_db_path, days=days, resolution=resolution, jetzt=jetzt,
    )
    verteilungen = collect_verteilungen(track_db_path, days=days, jetzt=jetzt)
    laeufe = collect_laeufe(state_db_path, days=days, jetzt=jetzt)

    # Zeitfenster-Startdatum für alle Links in den Track-Explorer (?since=JJJJ-MM-TT)
    seit = (jetzt - timedelta(days=days)).date().isoformat()

    artists = [
        {"name": artist, "tracks": count}
        for artist, count in daten["funnel"]["top_artists"]
    ]
    if sort_by == "name":
        artists.sort(
            key=lambda item: (item["name"] or "").casefold(),
            reverse=(sort_dir == "desc"),
        )
    elif sort_dir == "asc":
        artists.sort(key=lambda item: (item["tracks"], (item["name"] or "").casefold()))
    else:
        artists.sort(key=lambda item: (-item["tracks"], (item["name"] or "").casefold()))

    # Digest-Text nur laden, wenn beide Dateien vorhanden sind (weekly_digest_text öffnet sonst
    # TrackDB schreibend und legt fehlende Datenbanken an).
    digest_text = ""
    track_p = Path(track_db_path)
    state_p = Path(state_db_path)
    if track_p.is_file() and state_p.is_file():
        stats = calculate_stats(track_p, state_p, days=days)
        hat_wochendaten = any((
            stats.runs_total, stats.tracks_scanned, stats.tracks_inbox,
            stats.tracks_rejected, stats.likes, stats.dislikes, stats.later,
        ))
        if hat_wochendaten:
            digest_text = weekly_digest_text(cfg, stats)

    badges = {
        "gescannt": change_badge(verlauf["vorperiode"]["gescannt"], verlauf["summen"]["gescannt"]),
        "inbox": change_badge(verlauf["vorperiode"]["inbox"], verlauf["summen"]["inbox"]),
        "likes": change_badge(verlauf["vorperiode"]["likes"], verlauf["summen"]["likes"]),
    }

    template = _env.get_template("statistik.html")
    return HTMLResponse(template.render(
        daten=daten,
        verlauf=verlauf,
        verteilungen=verteilungen,
        laeufe=laeufe,
        artists=artists,
        digest_text=digest_text,
        resolution=resolution,
        sort_by=sort_by,
        sort_dir=sort_dir,
        seit=seit,
        badges=badges,
        tracks_url=_tracks_url,
    ))


@router.get("/api/statistik")
def api_statistik(request: Request):
    raw_days = request.query_params.get("days")
    if raw_days is None or raw_days == "":
        days = 7
    else:
        try:
            days = int(raw_days)
        except (ValueError, TypeError):
            days = -1
    try:
        track_db_path = request.app.state.cfg["state"]["track_db_path"]
        state_db_path = request.app.state.cfg["state"]["db_path"]
        daten = collect_statistics(track_db_path, state_db_path, days=days)
    except ValueError:
        return JSONResponse(
            {"error": "Zeitfenster muss zwischen 1 und 365 Tagen liegen."},
            status_code=400,
        )
    return JSONResponse(daten)


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request):
    cfg = request.app.state.cfg
    report = read_last_report(_audit_report_path(cfg))
    task_state = read_task_state(tasks_path(cfg), "audit")
    action_label = action_labels().get("audit", "Sammlungs-Audit starten")
    template = _env.get_template("audit.html")
    return HTMLResponse(template.render(
        report=report,
        task_state=task_state,
        action_label=action_label,
    ))


@router.get("/api/audit/report")
def api_audit_report(request: Request):
    report_path = _audit_report_path(request.app.state.cfg)
    if not report_path.is_file():
        return PlainTextResponse("Kein Audit-Bericht vorhanden", status_code=404)
    return RedirectResponse(url="/audit-report.html", status_code=307)


@router.get("/audit-report.html", response_class=HTMLResponse)
def audit_report_html(request: Request):
    """Liefert den zuletzt erzeugten Audit-Bericht direkt aus.

    `/api/audit/report` leitet hierher um; solange diese Route fehlte, lief die Weiterleitung
    ins 404 (Befund aus dem Projekt-Audit, #796).
    """
    report_path = _audit_report_path(request.app.state.cfg)
    if not report_path.is_file():
        return PlainTextResponse("Kein Audit-Bericht vorhanden", status_code=404)
    return HTMLResponse(report_path.read_text(encoding="utf-8", errors="replace"))


@router.get("/glossar", response_class=HTMLResponse)
def glossar_page(request: Request):
    # Rendert direkt aus glossary.py: keine zweite Pflege neben docs/glossar.md.
    template = _env.get_template("glossar.html")
    return HTMLResponse(template.render(glossar=GLOSSAR, status_badges=STATUS_BADGES))


def register(app) -> None:
    """Hängt die Routen dieses Bereichs an die App (Reihenfolge wie bisher)."""
    mount_router(app, router)
