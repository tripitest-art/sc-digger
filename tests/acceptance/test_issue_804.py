"""Akzeptanztests für Issue #804: Zellen der Statistikseite tragen `data-label`.

Grundlage: `base.html` blendet unter 900 px die Kopfzeile aus und schreibt den Spaltentitel
aus `data-label` vor den Wert (`td::before { content: attr(data-label) }`, leerer Wert =
kein Titel). Jede Zelle der Statistikseite braucht deshalb ihr Label.

Geprüft wird über HTTP (`create_app` + `TestClient`). Die Uhr steht fest (`FEST`), damit die
Testdaten sicher im Fenster `days=7` liegen und das Ergebnis nicht vom Kalender abhängt.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sc_digger.db import TrackDB
from sc_digger.models import Config
from sc_digger.web import statistik as statistik_mod
from sc_digger.web.app import create_app
from sc_digger.web.routes import reports as reports_mod

PASSWORD = "statistik-labels-password"
AUTH = ("sc-digger", PASSWORD)
FEST = datetime(2026, 3, 10, 12, 0, 0)

TABELLE = re.compile(r"<table[^>]*>(.*?)</table>", re.S)
ZEILE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
ZELLE = re.compile(r"<td([^>]*)>", re.S)
KOPF = re.compile(r"<th[^>]*>(.*?)</th>", re.S)
LABEL = re.compile(r'data-label="([^"]*)"')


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


@pytest.fixture
def feste_zeit(monkeypatch):
    """Hält die Uhr der Seite fest, damit „letzte sieben Tage“ reproduzierbar bleibt."""

    class StehendeZeit(datetime):
        @classmethod
        def now(cls, tz=None):
            return FEST

    monkeypatch.setattr(statistik_mod, "datetime", StehendeZeit)
    monkeypatch.setattr(reports_mod, "datetime", StehendeZeit)


def _zeit(vor_stunden: int) -> str:
    """Zeitstempel vor `vor_stunden`, Format wie in den Datenbanken."""
    return (FEST - timedelta(hours=vor_stunden)).strftime("%Y-%m-%d %H:%M:%S")


def _seed(tmp_path: Path) -> None:
    """Läufe und Tracks anlegen, die sicher im Fenster der letzten sieben Tage liegen."""
    with sqlite3.connect(tmp_path / "seen.sqlite") as db:
        db.execute(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, mode TEXT, ok INTEGER, "
            "found INTEGER, finished_at TEXT, error TEXT)"
        )
        db.executemany(
            "INSERT INTO runs (mode, ok, found, finished_at, error) VALUES (?, ?, ?, ?, ?)",
            [
                ("discover", 1, 40, _zeit(2), None),
                ("discover", 0, 0, _zeit(30), "Netzwerk-Timeout"),
                ("audit", 1, 0, _zeit(5), None),
            ],
        )

    with TrackDB(tmp_path / "tracks.sqlite") as db:
        db.db.executemany(
            "INSERT INTO tracks (path, mtime, size, artist, title, status, quality_status, "
            "bpm, key_camelot, format, bitrate_kbps, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("/inbox/eins.mp3", 1.0, 1, "Alpha", "Eins", "inbox", "ok",
                 158.0, "8A", "mp3", 320.0, _zeit(3)),
                ("/inbox/zwei.aiff", 1.0, 1, "Beta", "Zwei", "archive", "fake_transcode",
                 162.0, "9A", "aiff", None, _zeit(6)),
            ],
        )
        db.db.commit()


def _seite(tmp_path: Path) -> str:
    antwort = TestClient(create_app(_cfg(tmp_path), password=PASSWORD)).get(
        "/statistik?days=7", auth=AUTH)
    assert antwort.status_code == 200
    return antwort.text


def _tabellen(html: str) -> list[str]:
    return TABELLE.findall(html)


def _kopfzeilen(zeile: str) -> list[str]:
    titel = [re.sub(r"<[^>]+>", "", t) for t in KOPF.findall(zeile)]
    return [re.sub(r"\s*[▲▼]\s*", "", t).strip() for t in titel]


def test_jede_zelle_hat_ein_label_attribut(tmp_path: Path, feste_zeit):
    _seed(tmp_path)
    zellen = [attrs for rumpf in _tabellen(_seite(tmp_path)) for attrs in ZELLE.findall(rumpf)]

    assert zellen, "Keine Tabellenzellen auf der Seite"
    ohne = [attrs for attrs in zellen if not LABEL.search(attrs)]
    assert ohne == [], f"Zellen ohne data-label: {ohne}"


def test_label_ist_der_spaltentitel(tmp_path: Path, feste_zeit):
    _seed(tmp_path)
    geprueft = 0
    for rumpf in _tabellen(_seite(tmp_path)):
        thead = re.search(r"<thead.*?</thead>", rumpf, re.S)
        kopf = _kopfzeilen(thead.group(0)) if thead else []
        if not kopf:
            continue
        for zeile in ZEILE.findall(rumpf[thead.end():]):
            zellen = [LABEL.search(attrs).group(1) for attrs in ZELLE.findall(zeile)
                      if LABEL.search(attrs)]
            if not zellen or len(zellen) != len(kopf):
                continue                      # Hinweiszeile oder Zelle über mehrere Spalten
            assert zellen == kopf, f"Labels {zellen} passen nicht zu den Spalten {kopf}"
            geprueft += 1
    assert geprueft >= 3, "Keine Datenzeile mit vollständigen Labels gefunden"


def test_leeres_label_gibt_es_nicht_ohne_grund(tmp_path: Path, feste_zeit):
    """`data-label=""` ist der dokumentierte Ausstieg — nur für Zellen ohne eigene Spalte."""
    _seed(tmp_path)
    leer = [attrs for rumpf in _tabellen(_seite(tmp_path))
            for attrs in ZELLE.findall(rumpf)
            if LABEL.search(attrs) and LABEL.search(attrs).group(1) == ""]

    for attrs in leer:
        assert "colspan" in attrs, f"Leeres Label ohne colspan: {attrs}"


def test_regel_im_basislayout_bleibt_bestehen(tmp_path: Path, feste_zeit):
    """Ohne die Regel in base.html wäre kein Label sichtbar — sie darf nicht verschwinden."""
    html = _seite(tmp_path)

    assert 'content: attr(data-label)' in html
    assert re.search(r"@media\s*\(max-width:\s*900px\)", html)
    assert "<thead" in html, "Die Kopfzeile muss für breite Bildschirme erhalten bleiben"


def test_ohne_datenbanken_trotzdem_gueltig(tmp_path: Path, feste_zeit):
    html = _seite(tmp_path)          # keine Dateien angelegt: Seite muss trotzdem 200 liefern

    for rumpf in _tabellen(html):
        for attrs in ZELLE.findall(rumpf):
            assert LABEL.search(attrs), f"Zelle ohne data-label: {attrs}"
    assert not (tmp_path / "tracks.sqlite").exists() and not (tmp_path / "seen.sqlite").exists()
