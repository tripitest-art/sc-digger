"""Tests für die Web-Statistik-Seite und den Trend-Radar (Issue #658)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sc_digger.models import Config
from sc_digger.web.app import create_app
from sc_digger.web.statistik import (
    BPM_BAND_LABELS,
    MAX_DAYS,
    MIN_DAYS,
    collect_laeufe,
    collect_statistics,
    collect_verlauf,
    collect_verteilungen,
)

PASSWORD = "test-statistik-password"
AUTH = ("sc-digger", PASSWORD)


def _make_cfg(tmp_path: Path) -> Config:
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


def test_collect_statistics_fehlende_dateien_erzeugen_keine_dateien(tmp_path: Path):
    track_db = tmp_path / "nicht_da_tracks.sqlite"
    state_db = tmp_path / "nicht_da_state.sqlite"

    daten = collect_statistics(track_db, state_db, days=7)

    assert not track_db.exists()
    assert not state_db.exists()
    assert daten["days"] == 7
    assert daten["funnel"] == {
        "runs_total": 0,
        "runs_ok": 0,
        "tracks_scanned": 0,
        "tracks_inbox": 0,
        "tracks_rejected": 0,
        "likes": 0,
        "dislikes": 0,
        "later": 0,
        "top_artists": [],
    }
    assert daten["trends"] == {"artists": [], "tracks": [], "tags": []}


@pytest.mark.parametrize("invalid_days", [0, -1, 366, 1000, "7", None, True, False, 3.5])
def test_collect_statistics_validiert_days(tmp_path: Path, invalid_days):
    with pytest.raises(ValueError):
        collect_statistics(tmp_path / "tracks.sqlite", tmp_path / "seen.sqlite", days=invalid_days)


def test_collect_statistics_erlaubte_grenzwerte(tmp_path: Path):
    d_min = collect_statistics(tmp_path / "t.sqlite", tmp_path / "s.sqlite", days=MIN_DAYS)
    assert d_min["days"] == 1
    d_max = collect_statistics(tmp_path / "t.sqlite", tmp_path / "s.sqlite", days=MAX_DAYS)
    assert d_max["days"] == 365


def test_collect_statistics_mit_daten(tmp_path: Path):
    track_db = tmp_path / "tracks.sqlite"
    state_db = tmp_path / "seen.sqlite"

    now = datetime.now()
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    past_str = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")

    with sqlite3.connect(state_db) as db:
        db.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, mode TEXT, ok INTEGER, found INTEGER, finished_at TEXT, error TEXT)")
        db.execute("INSERT INTO runs VALUES (1, 'discover', 1, 50, ?, NULL)", (now_str,))
        db.execute("INSERT INTO runs VALUES (2, 'discover', 0, 10, ?, 'error')", (past_str,))

    with sqlite3.connect(track_db) as db:
        db.execute("""
            CREATE TABLE tracks (
                id INTEGER PRIMARY KEY,
                artist TEXT,
                title TEXT,
                status TEXT,
                quality_status TEXT,
                created_at TEXT
            )
        """)
        db.execute("INSERT INTO tracks VALUES (1, 'Artist A', 'Track 1', 'inbox', 'ok', ?)", (now_str,))
        db.execute("INSERT INTO tracks VALUES (2, 'Artist A', 'Track 2', 'inbox', 'ok', ?)", (now_str,))
        db.execute("INSERT INTO tracks VALUES (3, 'Artist B', 'Track 3', 'rejected', 'fake', ?)", (now_str,))

        db.execute("CREATE TABLE sc_feedback (sc_id INTEGER, value TEXT, updated_at TEXT)")
        db.execute("INSERT INTO sc_feedback VALUES (101, 'like', ?)", (now_str,))
        db.execute("INSERT INTO sc_feedback VALUES (102, 'dislike', ?)", (now_str,))
        db.execute("INSERT INTO sc_feedback VALUES (103, 'later', ?)", (now_str,))

        db.execute("""
            CREATE TABLE track_snapshots (
                id INTEGER PRIMARY KEY,
                sc_id INTEGER,
                artist TEXT,
                title TEXT,
                likes INTEGER,
                plays INTEGER,
                reposts INTEGER,
                comments INTEGER,
                tags TEXT,
                recorded_at TEXT
            )
        """)
        # Snapshot vor 3 Tagen
        snap_start = (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute(
            "INSERT INTO track_snapshots VALUES (1, 201, 'Artist T', 'Trending Track', 20, 100, 2, 1, '[\"schranz\", \"techno\"]', ?)",
            (snap_start,),
        )
        # Snapshot heute
        db.execute(
            "INSERT INTO track_snapshots VALUES (2, 201, 'Artist T', 'Trending Track', 40, 200, 5, 2, '[\"schranz\", \"techno\"]', ?)",
            (now_str,),
        )

        # Zweiter Track mit demselben Tag für calculate_tag_trends (min_tracks=2)
        db.execute(
            "INSERT INTO track_snapshots VALUES (3, 202, 'Artist Other', 'Other Track', 20, 50, 1, 0, '[\"schranz\"]', ?)",
            (snap_start,),
        )
        db.execute(
            "INSERT INTO track_snapshots VALUES (4, 202, 'Artist Other', 'Other Track', 30, 80, 2, 1, '[\"schranz\"]', ?)",
            (now_str,),
        )

    daten = collect_statistics(track_db, state_db, days=7)
    assert daten["days"] == 7
    assert daten["funnel"]["runs_total"] == 2
    assert daten["funnel"]["runs_ok"] == 1
    assert daten["funnel"]["tracks_scanned"] == 60
    assert daten["funnel"]["tracks_inbox"] == 2
    assert daten["funnel"]["tracks_rejected"] == 1
    assert daten["funnel"]["likes"] == 1
    assert daten["funnel"]["dislikes"] == 1
    assert daten["funnel"]["later"] == 1
    assert ("Artist A", 2) in daten["funnel"]["top_artists"]

    # Trends prüfen
    assert len(daten["trends"]["tracks"]) >= 1
    tr = daten["trends"]["tracks"][0]
    assert tr["artist"] == "Artist T"
    assert tr["title"] == "Trending Track"
    assert tr["delta_likes"] == 20
    assert tr["growth_rate"] == 1.0

    assert len(daten["trends"]["artists"]) >= 1
    ar = daten["trends"]["artists"][0]
    assert ar["name"] in ("Artist T", "Artist Other")
    assert "delta" in ar
    assert "growth_rate" in ar

    # Tag trends
    assert len(daten["trends"]["tags"]) >= 1
    tag = daten["trends"]["tags"][0]
    assert tag["tag"] == "schranz"
    assert tag["delta"] > 0
    assert "growth_rate" in tag


def test_statistik_web_routen(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, password=PASSWORD)

    with TestClient(app) as client:
        # Auth erforderlich
        unauth = client.get("/statistik")
        assert unauth.status_code == 401
        unauth_api = client.get("/api/statistik")
        assert unauth_api.status_code == 401

        # Standard-Aufruf ohne days -> 7 Tage
        res_default = client.get("/statistik", auth=AUTH)
        assert res_default.status_code == 200
        assert "7 Tage" in res_default.text
        assert "Pipeline-Funnel" in res_default.text

        # Aufruf mit days=30
        res_30 = client.get("/statistik?days=30", auth=AUTH)
        assert res_30.status_code == 200
        assert "30 Tage" in res_30.text

        # Ungültige Werte für /statistik -> 400 PlainText
        err1 = client.get("/statistik?days=0", auth=AUTH)
        assert err1.status_code == 400
        assert err1.text == "Zeitfenster muss zwischen 1 und 365 Tagen liegen."

        err2 = client.get("/statistik?days=400", auth=AUTH)
        assert err2.status_code == 400
        assert err2.text == "Zeitfenster muss zwischen 1 und 365 Tagen liegen."

        err3 = client.get("/statistik?days=abc", auth=AUTH)
        assert err3.status_code == 400
        assert err3.text == "Zeitfenster muss zwischen 1 und 365 Tagen liegen."

        # API-Aufruf Standard
        api_default = client.get("/api/statistik", auth=AUTH)
        assert api_default.status_code == 200
        assert api_default.json()["days"] == 7
        assert "funnel" in api_default.json()
        assert "trends" in api_default.json()

        # API mit Parametern
        api_30 = client.get("/api/statistik?days=30", auth=AUTH)
        assert api_30.status_code == 200
        assert api_30.json()["days"] == 30

        # Ungültige Werte für /api/statistik -> 400
        assert client.get("/api/statistik?days=0", auth=AUTH).status_code == 400
        assert client.get("/api/statistik?days=-5", auth=AUTH).status_code == 400
        assert client.get("/api/statistik?days=500", auth=AUTH).status_code == 400
        assert client.get("/api/statistik?days=invalid", auth=AUTH).status_code == 400


def test_status_seite_enthaelt_link_auf_statistik(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, password=PASSWORD)

    with TestClient(app) as client:
        res = client.get("/", auth=AUTH)
        assert res.status_code == 200
        assert "/statistik" in res.text
        assert "Alle Zeitfenster" in res.text


# ---------------------------------------------------------------- Issue #801


def test_verlauf_leere_db_und_ungueltige_parameter(tmp_path: Path):
    track_db = tmp_path / "leer_tracks.sqlite"
    state_db = tmp_path / "leer_seen.sqlite"
    # Leere SQLite-Dateien ohne Tabellen
    sqlite3.connect(track_db).close()
    sqlite3.connect(state_db).close()

    jetzt = datetime(2026, 4, 15, 10, 0, 0)
    res = collect_verlauf(track_db, state_db, days=10, resolution="woche", jetzt=jetzt)
    assert res["days"] == 10
    assert res["resolution"] == "woche"
    assert res["bis"] == "2026-04-15"
    assert len(res["buckets"]) == 2
    assert res["buckets"][-1]["label"] == "09.04.-15.04."
    assert res["summen"] == {"gescannt": 0, "inbox": 0, "likes": 0}
    assert res["vorperiode"] == {"gescannt": 0, "inbox": 0, "likes": 0}
    assert res["maxima"] == {"gescannt": 0, "inbox": 0, "likes": 0}

    for invalid_days in (0, -5, 366, True, "7"):
        with pytest.raises(ValueError):
            collect_verlauf(track_db, state_db, days=invalid_days, jetzt=jetzt)
    for invalid_res in ("monat", "jahr", ""):
        with pytest.raises(ValueError):
            collect_verlauf(track_db, state_db, days=7, resolution=invalid_res, jetzt=jetzt)


def test_verteilungen_raster_luecken_grenzen_und_altes_schema(tmp_path: Path):
    jetzt = datetime(2026, 4, 15, 10, 0, 0)
    ts = "2026-04-14 09:00:00"
    track_db = tmp_path / "tracks.sqlite"

    with sqlite3.connect(track_db) as db:
        db.execute(
            "CREATE TABLE tracks ("
            "id INTEGER PRIMARY KEY, bpm REAL, key_camelot TEXT, "
            "quality_status TEXT, format TEXT, bitrate_kbps REAL, created_at TEXT)"
        )
        # 10 verschiedene Keys -> Raster darf nur die 8 häufigsten enthalten; Lücken bleiben 0.
        rows = [
            (149.9, "1A", None, "wav", 1411.0, ts),
            (150.0, "2A", "ok", "mp3", 256.0, ts),
            (154.9, "2A", "ok", "mp3", 320.0, ts),
            (155.0, "3A", "ok", "flac", None, ts),
            (160.0, "4A", "clipped", "aiff", None, ts),
            (165.0, "5A", "ok", "mp3", 192.0, ts),
            (166.0, "6A", "ok", "mp3", 320.0, ts),
            (156.0, "7A", "ok", "mp3", 320.0, ts),
            (157.0, "8A", "ok", "mp3", 320.0, ts),
            (158.0, "9A", "ok", "mp3", 320.0, ts),
            (159.0, "10A", "ok", "mp3", 320.0, ts),
            (None, None, "ok", None, None, ts),
        ]
        db.executemany(
            "INSERT INTO tracks (bpm, key_camelot, quality_status, format, bitrate_kbps, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )

    vert = collect_verteilungen(track_db, days=7, jetzt=jetzt)
    assert [b["band"] for b in vert["bpm"]] == list(BPM_BAND_LABELS)
    bpm = {b["band"]: b["anzahl"] for b in vert["bpm"]}
    assert bpm == {"<150": 1, "150-154": 2, "155-159": 5, "160-164": 1, "165+": 2}

    # key_verteilung enthält alle 10 Keys (2A führt mit 2, Rest alphabetisch).
    assert len(vert["key_verteilung"]) == 10
    assert vert["key_verteilung"][0] == {"key": "2A", "anzahl": 2}

    # Raster begrenzt Spalten auf 8 und enthält 0-Zellen für Lücken.
    raster = vert["raster"]
    assert len(raster["spalten"]) == 8
    assert raster["spalten"][0] == "2A"
    assert raster["zeilen"] == list(BPM_BAND_LABELS)
    assert raster["werte"][raster["zeilen"].index("150-154")][0] == 2
    assert raster["werte"][raster["zeilen"].index("165+")][0] == 0

    qual = {q["status"]: q["anzahl"] for q in vert["qualitaet"]}
    assert qual["unknown"] == 1
    assert qual["clipped"] == 1

    formate = {f["format"]: f for f in vert["formate"]}
    assert formate["mp3"]["bitrate"] == 320
    assert formate["wav"]["bitrate"] == 1411
    assert formate["flac"]["bitrate"] is None

    # Minimales Schema ohne BPM/Key/Format-Spalten darf nicht werfen.
    alt_db = tmp_path / "alt_tracks.sqlite"
    with sqlite3.connect(alt_db) as db:
        db.execute("CREATE TABLE tracks (id INTEGER PRIMARY KEY, created_at TEXT)")
        db.execute("INSERT INTO tracks (created_at) VALUES (?)", (ts,))
    alt_vert = collect_verteilungen(alt_db, days=7, jetzt=jetzt)
    assert [b["anzahl"] for b in alt_vert["bpm"]] == [0, 0, 0, 0, 0]
    assert alt_vert["key_verteilung"] == []
    assert alt_vert["formate"] == []

    with pytest.raises(ValueError):
        collect_verteilungen(track_db, days=0, jetzt=jetzt)


def test_laeufe_neuester_fehler_und_altes_schema(tmp_path: Path):
    jetzt = datetime(2026, 4, 15, 10, 0, 0)
    state_db = tmp_path / "seen.sqlite"
    with sqlite3.connect(state_db) as db:
        db.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, mode TEXT, ok INTEGER, "
            "found INTEGER, finished_at TEXT, error TEXT)"
        )
        db.executemany(
            "INSERT INTO runs (mode, ok, found, finished_at, error) VALUES (?, ?, ?, ?, ?)",
            [
                ("scout", 0, 0, "2026-04-12 06:00:00", "Alter Fehler"),
                ("scout", 0, 0, "2026-04-14 06:00:00", "Neuer Fehler"),
                ("scout", 1, 5, "2026-04-15 06:00:00", None),
                ("discover", 1, 90, "2026-04-14 07:30:00", None),
            ],
        )

    laeufe = collect_laeufe(state_db, days=7, jetzt=jetzt)
    assert [e["mode"] for e in laeufe] == ["scout", "discover"]
    assert laeufe[0]["laeufe"] == 3
    assert laeufe[0]["ok"] == 1
    assert laeufe[0]["quote"] == 0.333
    assert laeufe[0]["letzter_fehler"] == "Neuer Fehler"
    assert laeufe[1]["letzter_fehler"] is None

    # Fehlendes Schema -> leere Liste, kein Fehler.
    leer_db = tmp_path / "leer_state.sqlite"
    sqlite3.connect(leer_db).close()
    assert collect_laeufe(leer_db, days=7, jetzt=jetzt) == []

    with pytest.raises(ValueError):
        collect_laeufe(state_db, days=366, jetzt=jetzt)


def test_statistik_seite_links_sortierung_und_leere_datenbanken(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    app = create_app(cfg, password=PASSWORD)

    # Ohne Datenbanken: 200 und keine Dateien angelegt.
    with TestClient(app) as client:
        leer = client.get("/statistik?days=7&resolution=unbekannt&sort=unbekannt&dir=unbekannt", auth=AUTH)
        assert leer.status_code == 200
        assert 'class="stat-verlauf"' in leer.text
        assert "/tracks?since=" in leer.text
    assert not (tmp_path / "tracks.sqlite").exists()
    assert not (tmp_path / "seen.sqlite").exists()

    # Mit aktuellen Daten: BPM, Key, Raster, Qualität, Läufe und Sortierung prüfen.
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(tmp_path / "seen.sqlite") as db:
        db.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, mode TEXT, ok INTEGER, "
            "found INTEGER, finished_at TEXT, error TEXT)"
        )
        db.execute("INSERT INTO runs VALUES (1, 'discover', 1, 50, ?, NULL)", (now_str,))
        db.execute("INSERT INTO runs VALUES (2, 'audit', 0, 0, ?, 'ffprobe fehlt')", (now_str,))

    with sqlite3.connect(tmp_path / "tracks.sqlite") as db:
        db.execute(
            "CREATE TABLE tracks (id INTEGER PRIMARY KEY, artist TEXT, title TEXT, "
            "status TEXT, quality_status TEXT, bpm REAL, key_camelot TEXT, "
            "format TEXT, bitrate_kbps REAL, created_at TEXT)"
        )
        db.executemany(
            "INSERT INTO tracks (artist, title, status, quality_status, bpm, key_camelot, "
            "format, bitrate_kbps, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("Zeta", "Track 1", "inbox", "ok", 156.0, "8A", "mp3", 320.0, now_str),
                ("Alpha", "Track 2", "inbox", "ok", 162.0, "9A", "mp3", 320.0, now_str),
                ("Alpha", "Track 3", "inbox", "fake_transcode", 158.0, "8A", "wav", None, now_str),
            ],
        )
        db.execute("CREATE TABLE sc_feedback (sc_id INTEGER, value TEXT, updated_at TEXT)")
        db.execute("INSERT INTO sc_feedback VALUES (1, 'like', ?)", (now_str,))

    with TestClient(app) as client:
        seite = client.get("/statistik?days=7&resolution=woche&sort=name&dir=asc", auth=AUTH)
        assert seite.status_code == 200
        assert "Wochenblöcke" in seite.text
        assert "key_camelot=8A" in seite.text
        assert "quality=fake_transcode" in seite.text
        assert "bpm_min=155" in seite.text
        assert "ffprobe fehlt" in seite.text
        # Bei sort=name&dir=asc steht Alpha vor Zeta.
        assert seite.text.index("Alpha") < seite.text.index("Zeta")

        seite_desc = client.get("/statistik?days=7&sort=name&dir=desc", auth=AUTH)
        assert seite_desc.status_code == 200
        assert seite_desc.text.index("Zeta") < seite_desc.text.index("Alpha")
