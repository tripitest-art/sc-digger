"""Wochenüberblick und Verlauf im Dashboard: Telegram-Digest auf /statistik, Verlauf auf /."""
from __future__ import annotations

import html
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient

import sc_digger.stats as stats_mod
from sc_digger.models import Config
from sc_digger.stats import send_weekly_digest, weekly_digest_text
from sc_digger.web.app import create_app
from sc_digger.web.statistik import collect_verlauf

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "woche-pw"
AUTH = ("sc", PASSWORD)


def make_cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    return cfg


def seed(tmp_path: Path) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(tmp_path / "seen.sqlite") as db:
        db.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY, mode TEXT, finished_at TEXT, "
                   "ok INTEGER, found INTEGER, error TEXT)")
        db.execute("INSERT INTO runs (mode, finished_at, ok, found) "
                   "VALUES ('discover', ?, 1, 120)", (now,))
    with sqlite3.connect(tmp_path / "tracks.sqlite") as db:
        db.execute("CREATE TABLE tracks (id INTEGER PRIMARY KEY, artist TEXT, title TEXT, "
                   "status TEXT, created_at TEXT, quality_status TEXT)")
        db.execute("INSERT INTO tracks (artist, title, status, created_at, quality_status) "
                   "VALUES ('Svetec', 'Acid Kick', 'inbox', ?, 'ok')", (now,))
        db.execute("INSERT INTO tracks (artist, title, status, created_at, quality_status) "
                   "VALUES ('Fake', 'Fake Kick', 'rejected', ?, 'fake')", (now,))
        db.execute("CREATE TABLE sc_feedback (id INTEGER PRIMARY KEY, value TEXT, updated_at TEXT)")
        db.execute("INSERT INTO sc_feedback (value, updated_at) VALUES ('like', ?)", (now,))


def text_of(response_text: str) -> str:
    match = re.search(r'<pre class="woche-text">(.*?)</pre>', response_text, re.DOTALL)
    assert match, "Wochenüberblick-Text fehlt auf /statistik"
    return html.unescape(match.group(1))


def test_wochenverlauf_liefert_14_tage_fuer_startseite(tmp_path: Path):
    seed(tmp_path)
    verlauf = collect_verlauf(
        tmp_path / "tracks.sqlite",
        tmp_path / "seen.sqlite",
        days=14,
    )
    assert len(verlauf["buckets"]) == 14
    assert verlauf["summen"] == {"gescannt": 120, "inbox": 1, "likes": 1}
    assert verlauf["maxima"]["gescannt"] == 120
    assert verlauf["maxima"]["inbox"] == 1

    leer = collect_verlauf(
        tmp_path / "fehlt_tracks.sqlite",
        tmp_path / "fehlt_seen.sqlite",
        days=14,
    )
    assert len(leer["buckets"]) == 14
    assert leer["summen"] == {"gescannt": 0, "inbox": 0, "likes": 0}
    assert not (tmp_path / "fehlt_tracks.sqlite").exists()
    assert not (tmp_path / "fehlt_seen.sqlite").exists()


def test_dashboard_text_equals_the_text_sent_to_telegram(tmp_path, monkeypatch):
    seed(tmp_path)
    cfg = make_cfg(tmp_path)
    sent: list[str] = []

    def fake_send(config, png, text, chat_id=None):
        sent.append(text)

    monkeypatch.setattr(stats_mod, "send_telegram_photo", fake_send)
    stats = send_weekly_digest(cfg)
    assert sent[0] == weekly_digest_text(cfg, stats)

    client = TestClient(create_app(cfg, password=PASSWORD))
    response = client.get("/statistik?days=7", auth=AUTH)
    assert response.status_code == 200
    assert "<details" in response.text
    assert text_of(response.text) == sent[0]


def test_dashboard_shows_digest_details_and_chart(tmp_path):
    seed(tmp_path)
    client = TestClient(create_app(make_cfg(tmp_path), password=PASSWORD))

    # Telegram-Digest-Text liegt aufklappbar auf /statistik (auch bei minimalem Schema).
    stat_resp = client.get("/statistik?days=7", auth=AUTH)
    assert stat_resp.status_code == 200
    text = text_of(stat_resp.text)
    assert text.startswith("📊 Woche im Überblick\n\nStatistiken der letzten 7 Tage:")
    assert "Qualitätsverteilung:" in text
    assert "fake: 1" in text
    assert "👍 Likes: 1" in text

    # Startseite zeigt statt <pre class="woche-text"> die 14-Tage-Verlaufskarte #wochenverlauf.
    start_resp = client.get("/", auth=AUTH)
    assert start_resp.status_code == 200
    assert '<pre class="woche-text">' not in start_resp.text
    assert 'id="wochenverlauf"' in start_resp.text
    assert 'class="verlauf-chart"' in start_resp.text
    assert '<rect class="verlauf-bar"' in start_resp.text
    assert 'href="/statistik"' in start_resp.text


def test_dashboard_without_databases_shows_hint(tmp_path):
    cfg = make_cfg(tmp_path)
    client = TestClient(create_app(cfg, password=PASSWORD))

    start_resp = client.get("/", auth=AUTH)
    assert start_resp.status_code == 200
    assert 'id="wochenverlauf"' in start_resp.text
    assert "Noch keine Daten für den 14-Tage-Verlauf vorhanden." in start_resp.text
    assert '<rect class="verlauf-bar"' not in start_resp.text

    stat_resp = client.get("/statistik?days=7", auth=AUTH)
    assert stat_resp.status_code == 200
    assert "Noch keine Daten für den Wochenüberblick vorhanden." in stat_resp.text
    assert '<pre class="woche-text">' not in stat_resp.text
    assert not (tmp_path / "tracks.sqlite").exists()
    assert not (tmp_path / "seen.sqlite").exists()
