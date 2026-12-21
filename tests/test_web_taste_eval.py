"""Tests für das Dashboard-Evaluierungs-Panel (`GET /api/taste/evaluate` und Button in `/tracks`)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from sc_digger.db import TrackDB, TrackRecord
from sc_digger.embeddings import pack_vector
from sc_digger.models import Config
from sc_digger.web.app import create_app

PASSWORD = "taste-eval-secret"
AUTH = ("sc-digger", PASSWORD)


def _make_cfg(tmp_path: Path) -> Config:
    return Config(raw={
        "state": {
            "db_path": str(tmp_path / "seen.sqlite"),
            "track_db_path": str(tmp_path / "tracks.db"),
            "health_db_path": str(tmp_path / "seen.sqlite"),
        },
        "download": {
            "inbox_dir": str(tmp_path / "inbox"),
            "collection_dir": str(tmp_path / "collection"),
        },
    })


def _seed_tracks_db(db_path: Path) -> None:
    db = TrackDB(db_path)
    for i in range(20):
        is_pos = i % 2 == 0
        vec = [1.0, 0.7, -0.6] if is_pos else [-1.0, -0.7, 0.6]
        vec = [v + i * 0.003 for v in vec]
        rec = db.upsert_track(
            TrackRecord(
                path=str(db_path.parent / f"track_{i:02d}.flac"),
                mtime=0.0,
                size=100,
                artist=f"Artist_{i // 2}",
                title=f"Track {i}",
                status="archive",
                sc_id=3000 + i,
            )
        )
        assert rec.id is not None
        day = f"2026-11-{i + 1:02d} 12:00:00"
        db.db.execute(
            "UPDATE tracks SET feedback = ?, created_at = ?, updated_at = ? WHERE id = ?",
            ("like" if is_pos else "dislike", day, day, rec.id),
        )
        db.db.execute(
            "INSERT INTO track_embeddings (track_id, model, dim, vector) VALUES (?, ?, ?, ?)",
            (rec.id, "discogs-maest-30s-pw-129e", len(vec), pack_vector(vec)),
        )
    db.db.commit()
    db.close()


def test_taste_evaluate_requires_auth(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    client = TestClient(create_app(cfg, password=PASSWORD))
    assert client.get("/api/taste/evaluate").status_code == 401
    assert client.get("/api/taste/evaluate", auth=("sc-digger", "falsch")).status_code == 401


def test_taste_evaluate_404_when_db_missing_or_empty_schema(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    client = TestClient(create_app(cfg, password=PASSWORD))

    resp = client.get("/api/taste/evaluate", auth=AUTH)
    assert resp.status_code == 404
    body = resp.json()
    assert body["ok"] is False
    assert body["error"]

    # Leere SQLite-Datei ohne Schema liefert ebenfalls 404 statt 500
    sqlite3.connect(cfg["state"]["track_db_path"]).close()
    resp_empty = client.get("/api/taste/evaluate", auth=AUTH)
    assert resp_empty.status_code == 404
    assert resp_empty.json()["ok"] is False


def test_taste_evaluate_400_for_invalid_test_ratio(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    _seed_tracks_db(Path(cfg["state"]["track_db_path"]))
    client = TestClient(create_app(cfg, password=PASSWORD))

    for bad in ("0", "0.0", "1", "1.0", "-0.2", "1.5", "abc", "nan", "inf"):
        resp = client.get(f"/api/taste/evaluate?test_ratio={bad}", auth=AUTH)
        assert resp.status_code == 400, bad
        body = resp.json()
        assert body["ok"] is False
        assert body["error"]


def test_taste_evaluate_200_and_read_only(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db_path = Path(cfg["state"]["track_db_path"])
    _seed_tracks_db(db_path)
    before_bytes = db_path.read_bytes()

    client = TestClient(create_app(cfg, password=PASSWORD))
    resp = client.get("/api/taste/evaluate?test_ratio=0.25", auth=AUTH)
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["embedding_model"] == "discogs-maest-30s-pw-129e"
    assert data["total_tracks"] == 20
    assert data["embedded_tracks"] == 20
    assert data["coverage"] == 1.0
    assert data["labeled_pos"] == 10
    assert data["labeled_neg"] == 10
    assert data["temporal"]["ok"] is True
    assert data["temporal"]["roc_auc"] >= 0.9
    assert data["temporal"]["precision_at_10"] is not None
    assert data["temporal"]["precision_at_50"] is not None
    assert data["temporal"]["pr_auc"] is not None
    assert data["temporal"]["baseline_positive_rate"] is not None
    assert data["unseen_artists"]["ok"] is True

    # Weder DB-Datei noch taste_model wurden verändert
    assert db_path.read_bytes() == before_bytes
    with TrackDB(db_path) as db:
        assert db.db.execute("SELECT COUNT(*) FROM taste_model").fetchone()[0] == 0


def test_tracks_page_renders_taste_eval_button_and_panel(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db_path = Path(cfg["state"]["track_db_path"])
    _seed_tracks_db(db_path)
    client = TestClient(create_app(cfg, password=PASSWORD))

    resp = client.get("/tracks", auth=AUTH)
    assert resp.status_code == 200
    html = resp.text
    assert "data-taste-info" in html
    assert "data-taste-eval-btn" in html
    assert "Modell prüfen" in html
    assert 'id="taste-eval-panel"' in html
    assert "/api/taste/evaluate" in html
    assert "runTasteEvaluation" in html
    assert "Abdeckung" in html
    assert "Zeit-Split" in html
    assert "Artist-Split" in html

    # Auch bei Teilantwort (#table-region) bleiben Button und Panel erhalten
    partial = client.get("/tracks", auth=AUTH, headers={"X-Sc-Digger-Partial": "1"})
    assert partial.status_code == 200
    assert "data-taste-eval-btn" in partial.text
    assert 'id="taste-eval-panel"' in partial.text
