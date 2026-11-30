"""Wochenüberblick im Dashboard: derselbe Text wie im Telegram-Digest plus Balkendiagramm."""
from __future__ import annotations

import html
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import sc_digger.stats as stats_mod
from sc_digger.models import Config
from sc_digger.stats import DigestStats, calculate_stats, send_weekly_digest, weekly_digest_text
from sc_digger.web.app import create_app
from sc_digger.web.status import weekly_chart_bars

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
    assert match, "Wochenüberblick-Karte fehlt auf der Startseite"
    return html.unescape(match.group(1))


def test_weekly_chart_bars_use_digest_values_in_order():
    stats = DigestStats(days=7, tracks_scanned=120, tracks_inbox=15,
                        tracks_rejected=4, likes=5, dislikes=2)
    bars = weekly_chart_bars(stats)
    assert [b["label"] for b in bars] == ["gescannt", "Inbox", "abgelehnt", "Likes", "Dislikes"]
    assert [b["value"] for b in bars] == [120, 15, 4, 5, 2]
    assert [b["height"] for b in bars] == [78, 10, 3, 3, 1]
    assert bars[0]["y"] == 18
    assert weekly_chart_bars(DigestStats(days=7)) == []
    assert weekly_chart_bars(None) == []


def test_dashboard_text_equals_the_text_sent_to_telegram(tmp_path, monkeypatch):
    seed(tmp_path)
    cfg = make_cfg(tmp_path)
    sent: list[str] = []

    def fake_send(config, png, text, chat_id=None):
        sent.append(text)

    monkeypatch.setattr(stats_mod, "send_telegram_photo", fake_send)
    stats = send_weekly_digest(cfg)
    assert sent[0] == weekly_digest_text(cfg, stats)

    response = TestClient(create_app(cfg, password=PASSWORD)).get("/", auth=AUTH)
    assert response.status_code == 200
    assert text_of(response.text) == sent[0]


def test_dashboard_shows_digest_details_and_chart(tmp_path):
    seed(tmp_path)
    response = TestClient(create_app(make_cfg(tmp_path), password=PASSWORD)).get("/", auth=AUTH)
    assert response.status_code == 200
    text = text_of(response.text)
    assert text.startswith("📊 Woche im Überblick\n\nStatistiken der letzten 7 Tage:")
    assert "Qualitätsverteilung:" in text
    assert "fake: 1" in text
    assert "👍 Likes: 1" in text
    heights = [int(h) for h in re.findall(r'<rect class="woche-bar"[^>]*height="(\d+)"',
                                          response.text)]
    assert len(heights) == 5
    assert heights[0] == 78  # gescannte Tracks sind der größte Balken
    for label in ("gescannt", "Inbox", "abgelehnt", "Likes", "Dislikes"):
        assert f'>{label}</text>' in response.text


def test_dashboard_without_databases_shows_hint(tmp_path):
    response = TestClient(create_app(make_cfg(tmp_path), password=PASSWORD)).get("/", auth=AUTH)
    assert response.status_code == 200
    assert "Noch keine Daten für den Wochenüberblick vorhanden." in response.text
    assert "<rect class=\"woche-bar\"" not in response.text
