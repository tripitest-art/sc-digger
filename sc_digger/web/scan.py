"""On-Demand-Check eines SoundCloud-Links für die Intake-Seite (Issues #231, #257).

``scan_url`` löst einen beliebigen SoundCloud-Link rein lesend auf – Playlist-Link → enthaltene
Tracks, Track-Link → Track-Station (wie ``main.run_link``) – und reichert jeden Treffer mit
BPM-Schätzung, Download-Art und dem Status aus Sammlung, Inbox und seen-DB an. Kein Download,
kein Telegram, kein Eintrag in die seen-DB.

Das Modul liegt bewusst neben ``app.py`` statt darin: ``routes/intake.py`` importiert es direkt
und muss nicht über das App-Modul zurückgreifen (Review-Befund zu #788).
"""
from __future__ import annotations

import sqlite3
from contextlib import closing

from ..models import Config
from ..pipeline import classify_download, dedupe, estimate_bpm
from ..soundcloud import SoundCloudClient
from .common import _SCAN_NOT_TRACK_OR_PLAYLIST, _ScanLinkError
from .database import _connect_readonly, _sc_id_from_path


def known_sc_statuses(cfg: Config) -> dict[int, str]:
    """SoundCloud-ID -> Status, rein lesend aus Track- und State-DB.

    Sammlung/Inbox/abgelehnt kommen aus dem Status der Track-DB (``[<sc_id>]`` im Dateinamen),
    „gesehen“ aus der seen-Tabelle der State-DB. Fehlt eine Datei oder Tabelle, wird sie
    übersprungen; der Rest bleibt nutzbar.
    """
    statuses: dict[int, str] = {}
    labels = {"archive": "in Sammlung", "inbox": "in Inbox", "rejected": "abgelehnt"}
    try:
        with closing(_connect_readonly(cfg["state"]["track_db_path"])) as db:
            for path, status in db.execute("SELECT path, status FROM tracks"):
                sc_id = _sc_id_from_path(path)
                if sc_id is not None and status in labels:
                    statuses[sc_id] = labels[status]
    except sqlite3.Error:
        pass
    try:
        with closing(_connect_readonly(cfg["state"]["db_path"])) as db:
            for (sc_id,) in db.execute("SELECT id FROM seen"):
                statuses.setdefault(int(sc_id), "gesehen")
    except sqlite3.Error:
        pass
    return statuses


def scan_url(cfg: Config, url: str) -> dict:
    """On-Demand-Check eines SoundCloud-Links für den Browser.

    Playlist-Link -> enthaltene Tracks, Track-Link -> Track-Station (wie ``main.run_link``).
    Rein lesend: kein Download, kein Telegram, kein Eintrag in der seen-DB.
    """
    sc = SoundCloudClient()
    kind = sc.resolve_kind(url)
    if kind == "playlist":
        label, tracks = sc.playlist_tracks(url, limit=200)
        source = f"Playlist: {label}"
    elif kind == "track":
        label, tracks = sc.track_station(url, limit=50)
        source = f"Station zu: {label}"
    else:
        raise _ScanLinkError(_SCAN_NOT_TRACK_OR_PLAYLIST)

    statuses = known_sc_statuses(cfg)
    items = []
    for track in dedupe(tracks):
        track.bpm = estimate_bpm(track)
        classify_download(track)
        items.append({
            "id": track.id,
            "artist": track.artist,
            "title": track.title,
            "url": track.url,
            "bpm": track.bpm,
            "duration_ms": track.duration_ms,
            "download_kind": track.download_kind.value,
            "download_link": track.download_link,
            "status": statuses.get(track.id, "neu"),
            # Engagement-Kennzahlen für die Meta-Zeile im Mix-Dashboard (Issue #257),
            # gleiche Werte wie in der Telegram-Darstellung.
            "plays": track.plays,
            "likes": track.likes,
            "reposts": track.reposts,
            "comments": track.comments,
            "like_ratio": track.like_ratio,
        })
    return {"source": source, "kind": kind, "total": len(items), "tracks": items}
