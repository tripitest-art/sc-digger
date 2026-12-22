from pathlib import Path

import pytest

from sc_digger.db import TrackDB, TrackRecord
from sc_digger.embeddings import pack_vector
from sc_digger.models import Config
from sc_digger.web.app import create_app
from sc_digger.web.database import query_taste_evaluation


def _seed_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "tracks.db"
    db = TrackDB(db_path)
    for i in range(20):
        is_pos = i % 2 == 0
        vec = [1.0, 0.8, -0.7] if is_pos else [-1.0, -0.8, 0.7]
        vec = [v + i * 0.004 for v in vec]
        rec = db.upsert_track(
            TrackRecord(
                path=str(tmp_path / f"track_{i:02d}.flac"),
                mtime=0.0,
                size=100,
                artist=f"Artist_{i // 2}",
                title=f"Track {i}",
                status="archive",
                sc_id=2000 + i,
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
    return db_path


def test_query_taste_evaluation_fehlende_db_und_ungueltiger_ratio(tmp_path: Path):
    assert query_taste_evaluation(tmp_path / "missing.db") is None

    db_path = _seed_db(tmp_path)
    with pytest.raises(ValueError):
        query_taste_evaluation(db_path, test_ratio=0.0)
    with pytest.raises(ValueError):
        query_taste_evaluation(db_path, test_ratio=1.0)


def test_query_taste_evaluation_liefert_kennzahlen_rein_lesend(tmp_path: Path):
    db_path = _seed_db(tmp_path)
    result = query_taste_evaluation(db_path, test_ratio=0.25)
    assert result is not None
    assert result["embedding_model"] == "discogs-maest-30s-pw-129e"
    assert result["labeled_pos"] == 10
    assert result["labeled_neg"] == 10
    assert result["temporal"]["ok"] is True
    assert result["temporal"]["roc_auc"] >= 0.9
    assert result["unseen_artists"]["ok"] is True

    # Rein lesend: kein Modell in taste_model geschrieben
    db = TrackDB(db_path)
    assert db.db.execute("SELECT COUNT(*) FROM taste_model").fetchone()[0] == 0
    db.close()


def test_app_registriert_taste_evaluate_route(tmp_path: Path):
    cfg = Config(raw={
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
    app = create_app(cfg, password="test-password")
    routes = {
        (method, route.path)
        for route in app.routes
        for method in getattr(route, "methods", []) or []
    }
    assert ("GET", "/api/taste/evaluate") in routes
