"""Tests für Issue #771: Retry-Warteschlange download_retries im Dashboard (/rejected, /, API)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from sc_digger.db import TrackDB
from sc_digger.models import Config
from sc_digger.retry import RetryQueue
from sc_digger.web.app import create_app
from sc_digger.web.database import dismiss_download_retry, query_download_retries

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "geheim-retries-771"
AUTH = ("sc-digger", PASSWORD)
SAME_ORIGIN = {"origin": "http://testserver"}


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    return cfg


def _seed(tmp_path: Path) -> Path:
    db_path = tmp_path / "seen.sqlite"
    with RetryQueue(db_path, max_attempts=2) as rq:
        rq.record_failure(
            SimpleNamespace(id=5001, url="https://soundcloud.com/a/one", title="Track One", artist="Artist One"),
            "Timeout beim Download",
        )
        t2 = SimpleNamespace(id=5002, url="https://soundcloud.com/b/two", title="Track Two", artist="Artist Two")
        rq.record_failure(t2, "HTTP 404")
        rq.record_failure(t2, "HTTP 404 dauerhaft")
    return db_path


def test_query_und_dismiss_fehlende_db_legt_nichts_an(tmp_path: Path):
    missing = tmp_path / "missing.sqlite"
    assert query_download_retries(missing) == {"total": 0, "pending": 0, "failed": 0, "items": []}
    assert dismiss_download_retry(missing, 5001) is False
    assert not missing.exists()


def test_query_download_retries_sortiert_pending_vor_failed(tmp_path: Path):
    db_path = _seed(tmp_path)
    data = query_download_retries(db_path)
    assert data["total"] == 2
    assert data["pending"] == 1
    assert data["failed"] == 1
    assert [it["sc_id"] for it in data["items"]] == [5001, 5002]
    assert data["items"][0]["status"] == "pending"
    assert data["items"][0]["attempts"] == 1
    assert data["items"][1]["status"] == "failed"
    assert data["items"][1]["attempts"] == 2
    assert "404" in data["items"][1]["last_error"]


def test_api_download_retries_und_dismiss(tmp_path: Path):
    _seed(tmp_path)
    cfg = _cfg(tmp_path)
    with TrackDB(cfg["state"]["track_db_path"]):
        pass
    client = TestClient(create_app(cfg, password=PASSWORD))

    # Auth-Pflicht
    assert client.get("/api/download-retries").status_code == 401
    assert client.post("/api/download-retries/5001/dismiss", headers=SAME_ORIGIN).status_code == 401

    # Liste abrufen
    resp = client.get("/api/download-retries", auth=AUTH)
    assert resp.status_code == 200
    assert resp.json()["total"] == 2

    # CSRF-Schutz
    assert client.post(
        "/api/download-retries/5001/dismiss",
        headers={"origin": "https://evil.example"},
        auth=AUTH,
    ).status_code == 403

    # Verwerfen + Activity-Log
    r_ok = client.post("/api/download-retries/5001/dismiss", headers=SAME_ORIGIN, auth=AUTH)
    assert r_ok.status_code == 200
    assert r_ok.json() == {"ok": True, "sc_id": 5001}
    with TrackDB(cfg["state"]["track_db_path"]) as tdb:
        entries = tdb.list_activity(limit=10)
        assert any(e.action == "dismiss_retry" and e.sc_id == 5001 for e in entries)

    # Zweiter Aufruf -> 404
    assert client.post("/api/download-retries/5001/dismiss", headers=SAME_ORIGIN, auth=AUTH).status_code == 404
    assert client.get("/api/download-retries", auth=AUTH).json()["total"] == 1


def test_rejected_und_statusseite_zeigen_download_retries(tmp_path: Path):
    _seed(tmp_path)
    client = TestClient(create_app(_cfg(tmp_path), password=PASSWORD))

    r_rej = client.get("/rejected", auth=AUTH)
    assert r_rej.status_code == 200
    html = r_rej.text
    assert 'id="download-retries"' in html
    assert "Track One" in html
    assert "Timeout beim Download" in html
    assert "Endgültig fehlgeschlagen" in html
    assert 'data-dismiss-retry="5001"' in html

    r_status = client.get("/", auth=AUTH)
    assert r_status.status_code == 200
    assert "/rejected#download-retries" in r_status.text
    assert "Download-Wiederholungen (2)" in r_status.text
