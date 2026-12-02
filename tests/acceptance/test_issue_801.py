"""Akzeptanztests für Issue #801: Statistik-Seite mit Verlauf, Verteilungen und Läufen je Modus.

Werte sind fest verdrahtet (jetzt=2026-03-10 12:00), damit der Test ohne Uhrzeit und
ohne Zufall läuft. days=7 heißt: Fenster 2026-03-03 12:00 bis 2026-03-10 12:00,
Vorperiode 2026-02-24 12:00 bis 2026-03-03 12:00.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sc_digger.db import TrackDB
from sc_digger.models import Config
from sc_digger.web.app import create_app
from sc_digger.web.database import query_tracks
from sc_digger.web.statistik import collect_laeufe, collect_verlauf, collect_verteilungen

PASSWORD = "statistik-verlauf-password"
AUTH = ("sc-digger", PASSWORD)
JETZT = datetime(2026, 3, 10, 12, 0, 0)


def _cfg(tmp_path: Path) -> Config:
    return Config(raw={
        "state": {
            "db_path": str(tmp_path / "seen.sqlite"),
            "track_db_path": str(tmp_path / "tracks.sqlite"),
            "health_db_path": str(tmp_path / "seen.sqlite"),
        },
        "download": {
            "inbox_dir": str(tmp_path / "inbox"),
            "collection_dir": str(tmp_path / "collection"),
        },
    })


def _seed(tmp_path: Path) -> tuple[Path, Path]:
    """Legt runs (state), tracks und sc_feedback (track DB) mit festen Zeitstempeln an."""
    track_db = tmp_path / "tracks.sqlite"
    state_db = tmp_path / "seen.sqlite"

    with sqlite3.connect(state_db) as db:
        db.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, mode TEXT, ok INTEGER, "
            "found INTEGER, finished_at TEXT, error TEXT)"
        )
        db.executemany(
            "INSERT INTO runs (mode, ok, found, finished_at, error) VALUES (?, ?, ?, ?, ?)",
            [
                ("discover", 1, 120, "2026-03-09 07:30:00", None),
                ("discover", 1, 80, "2026-03-05 07:30:00", None),
                ("discover", 0, 0, "2026-03-01 07:30:00", "Netzwerk-Timeout"),
                ("audit", 1, 0, "2026-03-08 20:00:00", None),
                ("audit", 0, 0, "2026-03-09 21:00:00", "ffprobe fehlt"),
            ],
        )

    with TrackDB(track_db) as db:
        db.db.executemany(
            "INSERT INTO tracks (path, mtime, size, artist, title, status, quality_status, "
            "bpm, key_camelot, format, bitrate_kbps, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("/inbox/neu-eins.mp3", 1.0, 1, "Alpha", "Neu Eins", "inbox", "ok",
                 158.0, "8A", "mp3", 320.0, "2026-03-09 08:00:00"),
                ("/inbox/neu-zwei.mp3", 1.0, 1, "Beta", "Neu Zwei", "inbox", "ok",
                 162.0, "9A", "mp3", 320.0, "2026-03-08 08:00:00"),
                ("/inbox/alt-drei.aiff", 1.0, 1, "Alpha", "Alt Drei", "archive", "fake_transcode",
                 155.0, "8A", "aiff", None, "2026-03-05 08:00:00"),
                ("/inbox/vorperiode.mp3", 1.0, 1, "Gamma", "Vorperiode Vier", "inbox", "ok",
                 150.0, "4A", "mp3", 320.0, "2026-03-01 08:00:00"),
            ],
        )
        db.db.executemany(
            "INSERT INTO sc_feedback (sc_id, value, updated_at) VALUES (?, ?, ?)",
            [
                (1, "like", "2026-03-09 09:00:00"),
                (2, "dislike", "2026-03-08 09:00:00"),
                (3, "like", "2026-03-01 09:00:00"),
            ],
        )
        db.db.commit()
    return track_db, state_db


# ---------------------------------------------------------------- Verlauf


def test_verlauf_ohne_datenbanken(tmp_path: Path):
    track_db = tmp_path / "nicht_da_tracks.sqlite"
    state_db = tmp_path / "nicht_da_seen.sqlite"

    verlauf = collect_verlauf(track_db, state_db, days=7, jetzt=JETZT)

    assert verlauf["days"] == 7
    assert verlauf["resolution"] == "tag"
    assert len(verlauf["buckets"]) == 7
    assert [b["bis"] for b in verlauf["buckets"]][-1] == "2026-03-10"
    assert verlauf["summen"] == {"gescannt": 0, "inbox": 0, "likes": 0}
    assert verlauf["vorperiode"] == {"gescannt": 0, "inbox": 0, "likes": 0}
    assert verlauf["maxima"] == {"gescannt": 0, "inbox": 0, "likes": 0}
    # Nur lesend: fehlende Dateien werden nicht angelegt.
    assert not track_db.exists() and not state_db.exists()


def test_verlauf_zaehlt_tage_summen_und_vorperiode(tmp_path: Path):
    track_db, state_db = _seed(tmp_path)

    verlauf = collect_verlauf(track_db, state_db, days=7, jetzt=JETZT)

    tage = {b["bis"]: b for b in verlauf["buckets"]}
    assert list(tage)[0] == "2026-03-04"
    assert list(tage)[-1] == "2026-03-10"
    assert tage["2026-03-09"]["gescannt"] == 120
    assert tage["2026-03-09"]["inbox"] == 1
    assert tage["2026-03-09"]["likes"] == 1
    assert tage["2026-03-08"]["inbox"] == 1
    assert tage["2026-03-08"]["likes"] == 0
    assert tage["2026-03-05"]["gescannt"] == 80
    assert tage["2026-03-10"]["gescannt"] == 0

    assert verlauf["summen"] == {"gescannt": 200, "inbox": 2, "likes": 1}
    assert verlauf["vorperiode"] == {"gescannt": 0, "inbox": 1, "likes": 1}
    assert verlauf["maxima"] == {"gescannt": 120, "inbox": 1, "likes": 1}


def test_verlauf_wochenaufloesung_und_validierung(tmp_path: Path):
    track_db, state_db = _seed(tmp_path)

    with pytest.raises(ValueError):
        collect_verlauf(track_db, state_db, days=0, jetzt=JETZT)
    with pytest.raises(ValueError):
        collect_verlauf(track_db, state_db, days=366, jetzt=JETZT)
    with pytest.raises(ValueError):
        collect_verlauf(track_db, state_db, days=7, resolution="monat", jetzt=JETZT)

    woche = collect_verlauf(track_db, state_db, days=14, resolution="woche", jetzt=JETZT)

    assert woche["resolution"] == "woche"
    assert len(woche["buckets"]) == 2
    assert woche["buckets"][-1]["bis"] == "2026-03-10"
    assert woche["summen"]["gescannt"] == 200


# ---------------------------------------------------------------- Verteilungen


def test_verteilungen_ohne_datenbank(tmp_path: Path):
    verteilungen = collect_verteilungen(tmp_path / "fehlt.sqlite", days=7, jetzt=JETZT)

    assert [b["anzahl"] for b in verteilungen["bpm"]] == [0, 0, 0, 0, 0]
    assert [b["band"] for b in verteilungen["bpm"]] == [
        "<150", "150-154", "155-159", "160-164", "165+",
    ]
    assert verteilungen["key_verteilung"] == []
    assert verteilungen["qualitaet"] == []
    assert verteilungen["formate"] == []
    assert verteilungen["raster"]["spalten"] == []
    assert verteilungen["raster"]["werte"] == [[0] * 0 for _ in range(5)]


def test_verteilungen_bpm_keys_qualitaet_formate(tmp_path: Path):
    track_db, _ = _seed(tmp_path)

    verteilungen = collect_verteilungen(track_db, days=7, jetzt=JETZT)

    bpm = {b["band"]: b["anzahl"] for b in verteilungen["bpm"]}
    assert bpm == {"<150": 0, "150-154": 0, "155-159": 2, "160-164": 1, "165+": 0}

    assert verteilungen["key_verteilung"] == [{"key": "8A", "anzahl": 2}, {"key": "9A", "anzahl": 1}]

    qualitaet = {q["status"]: q["anzahl"] for q in verteilungen["qualitaet"]}
    assert qualitaet == {"ok": 2, "fake_transcode": 1}

    formate = {f["format"]: f for f in verteilungen["formate"]}
    assert formate["mp3"]["anzahl"] == 2
    assert formate["mp3"]["bitrate"] == 320
    assert formate["aiff"]["anzahl"] == 1
    assert formate["aiff"]["bitrate"] is None

    raster = verteilungen["raster"]
    assert raster["spalten"] == ["8A", "9A"]
    assert raster["zeilen"] == ["<150", "150-154", "155-159", "160-164", "165+"]
    assert raster["werte"][raster["zeilen"].index("155-159")][raster["spalten"].index("8A")] == 2
    assert raster["werte"][raster["zeilen"].index("160-164")][raster["spalten"].index("9A")] == 1
    assert raster["werte"][raster["zeilen"].index("<150")][raster["spalten"].index("8A")] == 0


# ---------------------------------------------------------------- Läufe je Modus


def test_laeufe_je_modus(tmp_path: Path):
    _, state_db = _seed(tmp_path)

    laeufe = collect_laeufe(state_db, days=7, jetzt=JETZT)

    nach_modus = {e["mode"]: e for e in laeufe}
    assert nach_modus["discover"]["laeufe"] == 2
    assert nach_modus["discover"]["ok"] == 2
    assert nach_modus["discover"]["quote"] == 1.0
    assert nach_modus["discover"]["letzter_fehler"] is None
    assert nach_modus["audit"]["laeufe"] == 2
    assert nach_modus["audit"]["ok"] == 1
    assert nach_modus["audit"]["quote"] == 0.5
    assert nach_modus["audit"]["letzter_fehler"] == "ffprobe fehlt"
    # Gleiche Anzahl -> alphabetisch nach Modus.
    assert [e["mode"] for e in laeufe] == ["audit", "discover"]

    assert collect_laeufe(tmp_path / "nicht_da.sqlite", days=7, jetzt=JETZT) == []
    with pytest.raises(ValueError):
        collect_laeufe(state_db, days=0, jetzt=JETZT)


# ---------------------------------------------------------------- Zeitfilter im Explorer


def test_query_tracks_zeitfilter_since(tmp_path: Path):
    track_db, _ = _seed(tmp_path)

    assert query_tracks(track_db).total == 4
    gefiltert = query_tracks(track_db, since="2026-03-08")
    assert gefiltert.total == 2
    assert {t["title"] for t in gefiltert.items} == {"Neu Eins", "Neu Zwei"}
    assert query_tracks(track_db, since="2026-03-09").total == 1
    # Unbrauchbares Datum wird ignoriert, statt die Liste zu leeren.
    assert query_tracks(track_db, since="gestern").total == 4
    assert query_tracks(track_db, since="2026-13-45").total == 4


def test_tracks_seite_nimmt_since(tmp_path: Path):
    _seed(tmp_path)
    app = create_app(_cfg(tmp_path), password=PASSWORD)

    with TestClient(app) as client:
        res = client.get("/tracks?since=2026-03-08", auth=AUTH)

    assert res.status_code == 200
    assert "Neu Eins" in res.text
    assert "Alt Drei" not in res.text


# ---------------------------------------------------------------- Seiten


def test_statistik_seite_verlinkt_und_sortiert(tmp_path: Path):
    _seed(tmp_path)
    app = create_app(_cfg(tmp_path), password=PASSWORD)

    with TestClient(app) as client:
        seite = client.get("/statistik?days=7", auth=AUTH)
        assert seite.status_code == 200
        assert "Pipeline-Funnel" in seite.text
        assert 'class="stat-verlauf"' in seite.text
        assert "/tracks?since=" in seite.text
        assert "<details" in seite.text
        # Der Telegram-Text bleibt auffindbar, auch wenn er nicht mehr die Startseite füllt.
        assert "Woche im Überblick" in seite.text

        sortiert = client.get("/statistik?days=7&sort=tracks&dir=asc", auth=AUTH)
        assert sortiert.status_code == 200
        assert "sort=tracks" in sortiert.text
        assert "dir=desc" in sortiert.text

        assert client.get("/statistik?days=7&sort=quatsch", auth=AUTH).status_code == 200
        assert client.get("/statistik?days=0", auth=AUTH).status_code == 400
        assert client.get("/api/statistik?days=7", auth=AUTH).json()["days"] == 7


def test_startseite_ohne_digest_block(tmp_path: Path):
    _seed(tmp_path)
    app = create_app(_cfg(tmp_path), password=PASSWORD)

    with TestClient(app) as client:
        start = client.get("/", auth=AUTH)

    assert start.status_code == 200
    assert '<pre class="woche-text">' not in start.text
    assert 'id="wochenverlauf"' in start.text
    assert 'href="/statistik"' in start.text
