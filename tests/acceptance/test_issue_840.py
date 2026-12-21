import json
from pathlib import Path

import pytest

from sc_digger.db import TrackDB, TrackRecord
from sc_digger.embeddings import pack_vector
from sc_digger.main import run_taste_eval_cmd
from sc_digger.taste_eval import evaluate_taste, format_taste_eval


def _seed_track(
    db: TrackDB,
    *,
    path: str,
    artist: str,
    vec: list[float],
    feedback: str,
    created_at: str,
    sc_id: int | None = None,
    fingerprint: str | None = None,
    model: str = "discogs-maest-30s-pw-129e",
) -> int:
    rec = db.upsert_track(
        TrackRecord(
            path=path,
            mtime=0.0,
            size=100,
            artist=artist,
            title=Path(path).stem,
            status="archive",
            sc_id=sc_id,
            fingerprint=fingerprint,
        )
    )
    assert rec.id is not None
    tid = rec.id
    db.db.execute(
        "UPDATE tracks SET feedback = ?, created_at = ?, updated_at = ? WHERE id = ?",
        (feedback, created_at, created_at, tid),
    )
    db.db.execute(
        "INSERT INTO track_embeddings (track_id, model, dim, vector) VALUES (?, ?, ?, ?)",
        (tid, model, len(vec), pack_vector(vec)),
    )
    db.db.commit()
    return tid


def _build_separable_db(tmp_path: Path) -> TrackDB:
    db = TrackDB(tmp_path / "tracks.db")
    # 12 positive + 12 negative Tracks über 24 Tage und 12 verschiedene Artists
    for i in range(24):
        is_pos = i % 2 == 0
        vec = [1.0, 0.9, -0.8, 0.5] if is_pos else [-1.0, -0.9, 0.8, -0.5]
        # Kleine deterministische Variation je Track
        vec = [v + (i * 0.005) for v in vec]
        day = f"2026-11-{i + 1:02d} 12:00:00"
        _seed_track(
            db,
            path=str(tmp_path / f"t_{i:02d}.flac"),
            artist=f"Artist_{i // 2}",
            vec=vec,
            feedback="like" if is_pos else "dislike",
            created_at=day,
            sc_id=1000 + i,
        )
    # 2 unbewertete Tracks ohne Embedding für Abdeckungs-Prüfung
    db.upsert_track(TrackRecord(path=str(tmp_path / "no_emb_1.flac"), mtime=0.0, size=100, artist="Other", status="inbox"))
    db.upsert_track(TrackRecord(path=str(tmp_path / "no_emb_2.flac"), mtime=0.0, size=100, artist="Other", status="inbox"))
    return db


def test_evaluate_taste_trennbar_und_rein_lesend(tmp_path: Path):
    db = _build_separable_db(tmp_path)
    report = evaluate_taste(db, test_ratio=0.25)

    assert report.embedding_model == "discogs-maest-30s-pw-129e"
    assert report.total_tracks == 26
    assert report.embedded_tracks == 24
    assert 0.9 < report.coverage < 0.95
    assert report.labeled_pos == 12
    assert report.labeled_neg == 12

    assert report.temporal.ok is True
    assert report.temporal.roc_auc is not None and report.temporal.roc_auc >= 0.95
    assert report.temporal.precision_at_10 is not None and report.temporal.precision_at_10 >= 0.5
    assert report.temporal.baseline_positive_rate is not None

    assert report.unseen_artists.ok is True
    assert report.unseen_artists.roc_auc is not None and report.unseen_artists.roc_auc >= 0.95

    # Rein lesend: kein taste_model gespeichert
    assert db.db.execute("SELECT COUNT(*) FROM taste_model").fetchone()[0] == 0
    db.close()


def test_evaluate_taste_duplikate_nicht_doppelt_gezaehlt(tmp_path: Path):
    db = _build_separable_db(tmp_path)
    # Duplikat mit derselben sc_id wie Track 0, aber neuerem Zeitstempel
    _seed_track(
        db,
        path=str(tmp_path / "dup_of_0.flac"),
        artist="Artist_0",
        vec=[1.0, 0.9, -0.8, 0.5],
        feedback="like",
        created_at="2026-12-01 12:00:00",
        sc_id=1000,
    )
    report = evaluate_taste(db, test_ratio=0.25)
    # Durch Duplikat-Gruppierung bleiben es 12 eindeutige positive Beispiele
    assert report.labeled_pos == 12
    db.close()


def test_evaluate_taste_leere_db_und_ungueltiger_ratio(tmp_path: Path):
    db = TrackDB(tmp_path / "empty.db")
    with pytest.raises(ValueError):
        evaluate_taste(db, test_ratio=0.0)
    with pytest.raises(ValueError):
        evaluate_taste(db, test_ratio=1.0)

    report = evaluate_taste(db)
    assert report.embedding_model is None
    assert report.temporal.ok is False
    assert report.unseen_artists.ok is False
    assert isinstance(format_taste_eval(report), str)
    db.close()


def test_run_taste_eval_cmd_text_und_json(tmp_path: Path):
    db = _build_separable_db(tmp_path)
    db.close()
    cfg = {"state": {"track_db_path": str(tmp_path / "tracks.db")}}

    out_text = run_taste_eval_cmd(cfg, test_ratio=0.25, as_json=False)
    assert "ROC-AUC" in out_text

    out_json = run_taste_eval_cmd(cfg, test_ratio=0.25, as_json=True)
    parsed = json.loads(out_json)
    assert parsed["embedding_model"] == "discogs-maest-30s-pw-129e"
    assert parsed["temporal"]["ok"] is True
