"""Tests für den vollständigen Aktivitätsverlauf (Bot, Web-Aktionen und /verlauf)."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sc_digger import bot
from sc_digger.db import TrackDB, TrackRecord, log_activity
from sc_digger.models import Config, Track
from sc_digger.output import State
from sc_digger.web import app as web_app

ROOT = Path(__file__).resolve().parents[1]
CFG_PATH = ROOT / "config.yaml"
PASSWORD = "geheim-test-verlauf"
AUTH = ("sc", PASSWORD)


def _cfg(tmp_path: Path, monkeypatch) -> Config:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    cfg = Config.load(CFG_PATH)
    cfg.raw["state"] = {
        **cfg["state"],
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    return cfg


def _make_track(track_id: int, title: str, url: str) -> Track:
    return Track(
        id=track_id,
        title=title,
        url=url,
        artist="Artist",
        artist_url="https://soundcloud.com/a",
        created_at="2026-11-30T00:00:00Z",
        duration_ms=240000,
        genre="Hard Techno",
        tags=[],
        description="",
        bpm=150.0,
        plays=100,
        likes=10,
        reposts=1,
        comments=0,
        downloadable=False,
        has_downloads_left=False,
        purchase_url=None,
        purchase_title=None,
    )


def test_bot_retry_schreibt_verlauf(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    with State(cfg["state"]["db_path"]) as state:
        state.mark_rejected(
            _make_track(301, "Fake", "https://soundcloud.com/a/b"),
            reason="cutoff",
        )
    with TrackDB(cfg["state"]["track_db_path"]):
        pass

    antwort = bot.retry_reply(cfg, "/retry 301")
    assert "freigegeben" in antwort

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        entries = db.list_activity(limit=10)
    assert len(entries) == 1
    assert (entries[0].source, entries[0].action, entries[0].sc_id, entries[0].detail) == (
        "bot", "retry", 301, None
    )


def test_bot_match_override_schreibt_verlauf(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    bot.duplicate_override_reply(cfg, "/is_duplicate 555 schon im Ordner")
    bot.not_duplicate_reply(cfg, "/not_duplicate 556")

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        entries = db.list_activity(limit=10)
    assert [(e.source, e.action, e.sc_id, e.detail) for e in entries] == [
        ("bot", "match_override:not_duplicate", 556, None),
        ("bot", "match_override:already_in_collection", 555, "schon im Ordner"),
    ]


def test_bot_feedback_button_schreibt_verlauf(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setattr(bot, "telegram_call", lambda *a, **kw: {"ok": True, "result": True})

    for value, sc_id in (("like", 701), ("dislike", 702), ("later", 703)):
        bot.handle_callback(cfg, {
            "id": f"cb_{value}",
            "data": f"fb:{value}:{sc_id}",
            "message": {"message_id": 1, "chat": {"id": 42}},
        })

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        entries = db.list_activity(limit=10)
    assert [(e.source, e.action, e.sc_id, e.detail) for e in entries] == [
        ("bot", "feedback", 703, "later"),
        ("bot", "feedback", 702, "dislike"),
        ("bot", "feedback", 701, "like"),
    ]


def test_web_freie_tags_schreiben_verlauf(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        saved = db.upsert_track(TrackRecord(
            path="/music/inbox/test.wav",
            mtime=1.0,
            size=1,
            artist="Artist",
            title="Track",
            bpm=150.0,
            key_camelot="1A",
            sc_id=888,
        ))
        track_id = saved.id
        db.db.commit()

    client = TestClient(web_app.create_app(cfg, password=PASSWORD))
    resp = client.post(
        f"/api/tracks/{track_id}/tags",
        json={"tag": "  Peak-Time  "},
        headers={"Origin": "http://testserver"},
        auth=AUTH,
    )
    assert resp.status_code == 200
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        entries = db.list_activity(limit=10)
    assert len(entries) == 1
    assert (entries[0].source, entries[0].action, entries[0].sc_id, entries[0].detail) == (
        "web", "tag", 888, "peak-time"
    )


def test_web_retry_schreibt_verlauf(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    with State(cfg["state"]["db_path"]) as state:
        state.mark_rejected(
            _make_track(909, "Test", "https://soundcloud.com/a/c"),
            reason="clipping",
        )
    with TrackDB(cfg["state"]["track_db_path"]):
        pass

    client = TestClient(web_app.create_app(cfg, password=PASSWORD))
    resp = client.post(
        "/api/retry",
        json={"track_id": 909},
        headers={"Origin": "http://testserver"},
        auth=AUTH,
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        entries = db.list_activity(limit=10)
    assert len(entries) == 1
    assert (entries[0].source, entries[0].action, entries[0].sc_id, entries[0].detail) == (
        "web", "retry", 909, None
    )


def test_verlauf_leerzustand_navigation_und_blaettern(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch)
    client = TestClient(web_app.create_app(cfg, password=PASSWORD))

    leer = client.get("/verlauf", auth=AUTH)
    assert leer.status_code == 200
    assert 'href="/verlauf"' in leer.text
    assert "<table" not in leer.text
    assert "Noch keine Verlaufseinträge vorhanden." in leer.text

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        for i in range(5):
            log_activity(db.db, "web", f"aktion_{i}", sc_id=100 + i, detail=f"d{i}")
        db.db.commit()

    seite1 = client.get("/verlauf?limit=2&offset=0", auth=AUTH)
    assert seite1.status_code == 200
    assert "aktion_4" in seite1.text
    assert "aktion_3" in seite1.text
    assert "aktion_2" not in seite1.text
    assert "/verlauf?limit=2&amp;offset=2" in seite1.text

    seite2 = client.get("/verlauf?limit=2&offset=2", auth=AUTH)
    assert seite2.status_code == 200
    assert "aktion_2" in seite2.text
    assert "aktion_1" in seite2.text
    assert "aktion_4" not in seite2.text
