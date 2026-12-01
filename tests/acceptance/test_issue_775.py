"""Akzeptanztests: Verlauf-Seite und Verlaufseintrag für abgehakte Gates und Käufe."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sc_digger.db import TrackDB, log_activity
from sc_digger.models import Config
from sc_digger.web import app as web_app

ROOT = Path(__file__).resolve().parents[2]
CFG_PATH = ROOT / "config.yaml"
if not CFG_PATH.is_file():  # issuecheck legt den Block außerhalb des Repos ab
    CFG_PATH = Path.cwd() / "config.yaml"
PASSWORD = "geheim-verlauf-4711"
AUTH = ("sc", PASSWORD)
GATE_SC = 4811


def _setup(tmp_path):
    """Track-DB mit einem Gate und ein Testclient auf denselben Pfaden."""
    track_db = tmp_path / "track.sqlite"
    with TrackDB(track_db) as db:
        db.upsert_gate_item(GATE_SC, "Titel", "Artist", "https://gate.example/x")
    cfg = Config.load(CFG_PATH)
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(track_db),
    }
    return TestClient(web_app.create_app(cfg, password=PASSWORD)), track_db


def _verlauf(track_db) -> list:
    with TrackDB(track_db) as db:
        return db.list_activity(limit=50)


def test_item_done_schreibt_verlauf(tmp_path):
    client, track_db = _setup(tmp_path)
    antwort = client.post("/api/item-done", json={"kind": "gate", "sc_id": GATE_SC}, auth=AUTH)
    assert antwort.status_code == 200
    eintraege = _verlauf(track_db)
    assert (eintraege[0].source, eintraege[0].action, eintraege[0].detail) == (
        "web", "done:gate", "erledigt"
    )


def test_item_done_zuruecknehmen_schreibt_verlauf(tmp_path):
    client, track_db = _setup(tmp_path)
    client.post("/api/item-done", json={"kind": "gate", "sc_id": GATE_SC}, auth=AUTH)
    client.post("/api/item-done", json={"kind": "gate", "sc_id": GATE_SC, "done": False}, auth=AUTH)
    assert _verlauf(track_db)[0].detail == "zurückgenommen"


def test_verlauf_seite_zeigt_eintraege(tmp_path):
    client, _ = _setup(tmp_path)
    client.post("/api/item-done", json={"kind": "gate", "sc_id": GATE_SC}, auth=AUTH)
    antwort = client.get("/verlauf", auth=AUTH)
    assert antwort.status_code == 200
    assert "done:gate" in antwort.text


def test_list_activity_mit_offset(tmp_path):
    with TrackDB(tmp_path / "t.sqlite") as db:
        for i in range(5):
            log_activity(db.db, "web", f"a{i}")
        assert [e.action for e in db.list_activity(limit=50)] == ["a4", "a3", "a2", "a1", "a0"]
        assert [e.action for e in db.list_activity(limit=2, offset=1)] == ["a3", "a2"]
