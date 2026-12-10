"""Routen für den Harmonic Mix Finder und den Set-Builder (M3U8 & Rekordbox-XML)."""
from __future__ import annotations

import math
import sqlite3
import unicodedata
from urllib.parse import quote
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from ... import rekordbox
from ...dj_export import Playlist, order_harmonic
from ...harmonic import find_mix_candidates
from ..common import (
    _ReadOnlyTrackDB,
    _env,
    _m3u8_filename,
    _m3u8_safe,
    _payload_float,
    _query_float,
    _require_json_content_type,
    _same_origin,
    _xml_filename,
    mount_router,
)
from ..database import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    _connect_readonly,
    _set_builder_entries,
    load_tracks_for_set_builder,
)

router = APIRouter()


def render_set_xml(
    playlist: Playlist,
    name: str = "set",
    path_map: dict[str, str] | None = None,
) -> str:
    """Erzeugt eine Rekordbox-XML (UTF-8) für eine berechnete Set-Builder-Playlist.

    - Wurzel: `<DJ_PLAYLISTS Version="1.0.0">` mit `<PRODUCT Name="rekordbox" Version="6.0.0" Company="Pioneer DJ" />`.
    - `<COLLECTION Entries="{N}">`: für jeden Eintrag `pos, entry` in `enumerate(playlist.entries, 1)` ein `<TRACK>`-Element mit:
      - `TrackID`: `str(pos)`
      - `Name`: `entry.title or Path(entry.path).stem`
      - `Artist`: `entry.artist or ""`
      - `TotalTime`: `str(int(round(entry.duration_s or 0)))`
      - `Tonality`: `entry.camelot or ""`
      - `AverageBpm`: `f"{entry.bpm:.2f}"` (nur wenn `entry.bpm is not None`)
      - `Location`: falls `path_map` angegeben ist und `rekordbox.laptop_location(Path(entry.path), path_map)` einen Wert liefert, diesen verwenden; sonst Fallback über `rekordbox.laptop_location(Path(entry.path), {"/": ""})` bzw. `"file://localhost/" + Path(entry.path).as_posix().lstrip("/")`, sodass kein Track aus der Kette verloren geht.
    - `<PLAYLISTS>`: Wurzelknoten `<NODE Type="0" Name="ROOT" Count="1">`, darunter Ordner `<NODE Type="0" Name="sc-digger" Count="1">`, darunter Playlist-Knoten `<NODE Type="1" Name="{bereinigter_name}" KeyType="0" Entries="{N}">` mit `<TRACK Key="{pos}" />` in exakt der Reihenfolge von `playlist.entries`. Ist `name` leer oder nur Whitespace, wird `"set"` verwendet.
    - Verändert keine Dateien auf der Festplatte und keine Datenbank.
    """
    clean_name = (name or "").strip() or "set"
    root = ET.Element("DJ_PLAYLISTS", {"Version": "1.0.0"})
    ET.SubElement(
        root,
        "PRODUCT",
        {"Name": "rekordbox", "Version": "6.0.0", "Company": "Pioneer DJ"},
    )

    n_entries = str(len(playlist.entries))
    collection = ET.SubElement(root, "COLLECTION", {"Entries": n_entries})

    for pos, entry in enumerate(playlist.entries, 1):
        pos_str = str(pos)
        entry_path = Path(entry.path)
        track_name = rekordbox._xml_safe(entry.title or entry_path.stem)
        artist = rekordbox._xml_safe(entry.artist or "")
        safe_dur = rekordbox._finite_nonneg(entry.duration_s) or 0.0
        total_time = str(int(round(safe_dur)))
        tonality = rekordbox._xml_safe(entry.camelot or "")

        loc: str | None = None
        if path_map:
            loc = rekordbox.laptop_location(entry_path, path_map)
        if not loc:
            loc = rekordbox.laptop_location(entry_path, {"/": ""})
        if not loc:
            rel = unicodedata.normalize("NFC", entry_path.as_posix().lstrip("/"))
            loc = "file://localhost/" + quote(rel, safe="/:")

        attr = {
            "TrackID": pos_str,
            "Name": track_name,
            "Artist": artist,
            "TotalTime": total_time,
            "Tonality": tonality,
            "Location": rekordbox._xml_safe(loc),
        }
        safe_bpm = rekordbox._finite_pos(entry.bpm)
        if safe_bpm is not None:
            attr["AverageBpm"] = f"{safe_bpm:.2f}"

        ET.SubElement(collection, "TRACK", attr)

    playlists_elem = ET.SubElement(root, "PLAYLISTS")
    root_node = ET.SubElement(
        playlists_elem, "NODE", {"Type": "0", "Name": "ROOT", "Count": "1"}
    )
    folder_node = ET.SubElement(
        root_node, "NODE", {"Type": "0", "Name": "sc-digger", "Count": "1"}
    )
    playlist_node = ET.SubElement(
        folder_node,
        "NODE",
        {"Type": "1", "Name": rekordbox._xml_safe(clean_name), "KeyType": "0", "Entries": n_entries},
    )
    for pos in range(1, len(playlist.entries) + 1):
        ET.SubElement(playlist_node, "TRACK", {"Key": str(pos)})

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


def _render_m3u8(playlist: Playlist, name: str) -> str:
    """Playlist als M3U8-Text mit vollständigen Pfaden und Segmentmarken.

    ``dj_export`` schreibt die Datei selbst; für die HTTP-Antwort wird der Text direkt
    gebraucht. Alle Felder laufen durch :func:`_m3u8_safe`, damit ein Titel mit
    Zeilenumbruch keine zusätzliche Anweisung einschleusen kann.
    """
    lines = ["#EXTM3U"]
    if name:
        lines.append(f"#PLAYLIST:{_m3u8_safe(name)}")
    transitions = iter(playlist.transitions)
    for pos, entry in enumerate(playlist.entries):
        if pos > 0:
            transition = next(transitions, None)
            if transition is not None and transition["typ"] == "schnitt":
                lines.append(f"# Segment {transition['segment']} (harmonisch fortlaufend)")
        seconds = int(entry.duration_s) if entry.duration_s else -1
        info = f"{entry.artist} - {entry.title}" if entry.artist else entry.title
        tag = (
            f"{entry.camelot or '--'} · {entry.bpm:.0f} BPM"
            if entry.bpm else f"{entry.camelot or '--'} · -- BPM"
        )
        lines.append(f"#EXTINF:{seconds},{_m3u8_safe(info)} [{_m3u8_safe(tag)}]")
        lines.append(_m3u8_safe(entry.path))
    return "\n".join(lines) + "\n"


def _build_set_playlist(
    track_db_path: str | Path,
    *,
    bpm_min: float | None,
    bpm_max: float | None,
    status: str | None,
    track_ids: list[int] | None,
) -> Playlist:
    """Kandidaten lesen und harmonisch sortieren (``order_harmonic``).

    Mit ``track_ids`` wird bereits in SQL gefiltert, damit die Auswahl nicht am
    Standard-Limit hängt; ohne Auswahl gilt das Limit der lesenden Abfrage.
    """
    if track_ids is not None:
        entries = [
            entry
            for _, entry in _set_builder_entries(
                track_db_path,
                bpm_min=bpm_min,
                bpm_max=bpm_max,
                status=status,
                track_ids=track_ids,
                limit=MAX_LIMIT,
            )
        ]
    else:
        entries = load_tracks_for_set_builder(
            track_db_path,
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            status=status,
            limit=DEFAULT_LIMIT,
        )
    return order_harmonic(entries)


@router.get("/mix", response_class=HTMLResponse)
def mix_page(request: Request):
    # Harmonic Mix Finder (Issue #231): dieselbe Auswahl wie der Telegram-Befehl /mix,
    # aber als Formular. Nur lesend – die Track-DB wird über mode=ro geöffnet, damit ein
    # GET keine Datei und kein Schema anlegt.
    params = request.query_params
    key = (params.get("key") or "").strip()
    bpm_raw = (params.get("bpm") or "").strip()
    tol_raw = (params.get("tol") or "").strip()
    cmin_raw = (params.get("cmin") or "").strip()
    cmax_raw = (params.get("cmax") or "").strip()
    bpm = _query_float(bpm_raw)
    tolerance = _query_float(tol_raw)
    cmin = _query_float(cmin_raw)
    cmax = _query_float(cmax_raw)
    candidates: list = []
    error: str | None = None
    searched = bool(key)
    if searched:
        if bpm is None:
            error = "Bitte eine Ziel-BPM angeben."
        elif (cmin_raw and cmin is None) or (cmax_raw and cmax is None):
            error = "Helligkeit bitte als Zahl in Hz angeben."
        else:
            if tolerance is None or tolerance <= 0:
                tolerance = 3.0
            try:
                with closing(_connect_readonly(request.app.state.cfg["state"]["track_db_path"])) as db:
                    candidates = find_mix_candidates(
                        _ReadOnlyTrackDB(db), key, bpm,
                        bpm_tolerance=tolerance, limit=30,
                        centroid_min=cmin, centroid_max=cmax,
                    )
            except ValueError as exc:
                error = str(exc)
            except sqlite3.Error:
                error = "Track-Datenbank nicht lesbar."
    template = _env.get_template("mix.html")
    return HTMLResponse(template.render(
        key=key, bpm=bpm_raw, tol=tol_raw, cmin=cmin_raw, cmax=cmax_raw,
        candidates=candidates, error=error, searched=searched,
    ))


# Harmonischer Set-Builder (Issue #340): dieselbe Graph-Optimierung wie
# `python -m sc_digger.dj_export`, aber auf Abruf aus der Track-DB. Beide Routen
# lesen nur; die Playlist landet als M3U8 im Browser, nicht auf der Sammlung.
@router.post("/api/set-builder")
async def api_set_builder(request: Request):
    ct_err = _require_json_content_type(request)
    if ct_err is not None:
        return ct_err
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)

    raw_ids = payload.get("track_ids")
    if raw_ids is None:
        track_ids = None
    elif isinstance(raw_ids, list):
        if any(isinstance(item, bool) for item in raw_ids):
            return JSONResponse(
                {"ok": False, "error": "track_ids müssen Zahlen sein"}, status_code=400
            )
        try:
            track_ids = [int(item) for item in raw_ids]
        except (TypeError, ValueError):
            return JSONResponse(
                {"ok": False, "error": "track_ids müssen Zahlen sein"}, status_code=400
            )
    else:
        return JSONResponse(
            {"ok": False, "error": "track_ids muss eine Liste sein"}, status_code=400
        )

    playlist = _build_set_playlist(
        request.app.state.cfg["state"]["track_db_path"],
        bpm_min=_payload_float(payload.get("bpm_min")),
        bpm_max=_payload_float(payload.get("bpm_max")),
        status=str(payload.get("status") or "").strip() or None,
        track_ids=track_ids,
    )
    return JSONResponse({
        "ok": True,
        "total_tracks": len(playlist.entries),
        "segments": playlist.segments,
        "playlist": [
            {
                "pos": pos,
                "artist": entry.artist,
                "title": entry.title,
                "bpm": entry.bpm,
                "camelot": entry.camelot,
                "path": str(entry.path),
            }
            for pos, entry in enumerate(playlist.entries, 1)
        ],
        "transitions": [
            {
                key: transition[key]
                for key in ("typ", "von", "nach", "harmonisch",
                            "kosten", "dbpm", "warnung")
            }
            for transition in playlist.transitions
        ],
    })


@router.get("/api/set-builder/m3u8")
def api_set_builder_m3u8(request: Request):
    params = request.query_params
    name = (params.get("name") or "set").strip() or "set"
    raw_ids = (params.get("track_ids") or "").strip()
    track_ids: list[int] | None = None
    if raw_ids:
        try:
            track_ids = [int(part) for part in raw_ids.split(",") if part.strip()]
        except ValueError:
            return PlainTextResponse(
                "track_ids müssen Zahlen sein", status_code=400
            )
    playlist = _build_set_playlist(
        request.app.state.cfg["state"]["track_db_path"],
        bpm_min=_query_float(params.get("bpm_min")),
        bpm_max=_query_float(params.get("bpm_max")),
        status=(params.get("status") or "").strip() or None,
        track_ids=track_ids,
    )
    return Response(
        content=_render_m3u8(playlist, name),
        media_type="application/x-mpegurl",
        headers={
            "Content-Disposition": f'attachment; filename="{_m3u8_filename(name)}"'
        },
    )


@router.post("/api/mix/export-xml")
async def api_mix_export_xml(request: Request) -> Response:
    """Nimmt denselben JSON-Payload wie POST /api/set-builder entgegen:
    {"bpm_min": ..., "bpm_max": ..., "status": ..., "track_ids": [...], "name": "set"}.

    - Erfordert HTTP-Basic-Auth wie alle anderen Dashboard-Routen.
    - Ungültiges JSON oder Payload ist kein dict -> HTTP 400 mit JSON {"ok": False, "error": ...}.
    - `track_ids` angegeben, aber keine Liste aus ganzen Zahlen -> HTTP 400 mit JSON {"ok": False, "error": ...}.
    - Berechnet die Playlist über `_build_set_playlist(...)` (rein lesend).
    - Liest `path_map` optional aus `app.state.cfg.raw.get("rekordbox", {}).get("path_map")` (falls dict, sonst `{}`).
    - Antwortet mit HTTP 200, `media_type="application/xml"`, Header `Content-Disposition: attachment; filename="<bereinigt>.xml"` und dem von `render_set_xml` erzeugten XML-String.
    """
    ct_err = _require_json_content_type(request)
    if ct_err is not None:
        return ct_err
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Ungültiges JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "Ungültiger Payload"}, status_code=400)

    raw_ids = payload.get("track_ids")
    if raw_ids is None:
        track_ids = None
    elif isinstance(raw_ids, list):
        if not all(isinstance(item, int) and not isinstance(item, bool) for item in raw_ids):
            return JSONResponse(
                {"ok": False, "error": "track_ids müssen ganze Zahlen sein"}, status_code=400
            )
        track_ids = [int(item) for item in raw_ids]
    else:
        return JSONResponse(
            {"ok": False, "error": "track_ids muss eine Liste sein"}, status_code=400
        )

    name = str(payload.get("name") or "set").strip() or "set"
    filename = _xml_filename(name)

    cfg = request.app.state.cfg
    playlist = _build_set_playlist(
        cfg["state"]["track_db_path"],
        bpm_min=_payload_float(payload.get("bpm_min")),
        bpm_max=_payload_float(payload.get("bpm_max")),
        status=str(payload.get("status") or "").strip() or None,
        track_ids=track_ids,
    )

    path_map: dict[str, str] = {}
    cfg_raw = getattr(cfg, "raw", None)
    if isinstance(cfg_raw, dict):
        rb_cfg = cfg_raw.get("rekordbox")
        if isinstance(rb_cfg, dict):
            pm = rb_cfg.get("path_map")
            if isinstance(pm, dict):
                path_map = pm

    xml_content = render_set_xml(playlist, name=name, path_map=path_map)
    return Response(
        content=xml_content,
        media_type="application/xml",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"'
        },
    )


def register(app) -> None:
    """Hängt die Routen dieses Bereichs an die App (Reihenfolge wie bisher)."""
    mount_router(app, router)
