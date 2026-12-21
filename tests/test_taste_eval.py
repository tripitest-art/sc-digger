"""Tests für sc_digger/taste_eval.py und CLI `taste --evaluate` (Issue #840)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

import sc_digger.main as main_mod
from sc_digger.db import TrackDB, TrackRecord
from sc_digger.embeddings import pack_vector
from sc_digger.taste import save_taste_model, train_taste_model
from sc_digger.taste_eval import (
    _pr_auc,
    _precision_at_k,
    _roc_auc,
    _split_unseen_artists,
    _TrackGroup,
    evaluate_taste,
    format_taste_eval,
)

ROOT = Path(__file__).resolve().parents[1]


def _seed(
    db: TrackDB,
    *,
    path: str,
    artist: str | None,
    vec: list[float],
    feedback: str | None,
    created_at: str,
    sc_id: int | None = None,
    fingerprint: str | None = None,
    status: str = "archive",
    adopted_at: str | None = None,
    model: str = "discogs-maest-30s-pw-129e",
) -> int:
    rec = db.upsert_track(
        TrackRecord(
            path=path,
            mtime=0.0,
            size=100,
            artist=artist,
            title=Path(path).stem,
            status=status,
            sc_id=sc_id,
            fingerprint=fingerprint,
            adopted_at=adopted_at,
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


def _seed_balanced(tmp_path: Path, *, count: int = 24) -> TrackDB:
    db = TrackDB(tmp_path / "tracks.db")
    for i in range(count):
        is_pos = i % 2 == 0
        base = [1.0, 0.8, -0.7, 0.4] if is_pos else [-1.0, -0.8, 0.7, -0.4]
        vec = [v + i * 0.005 for v in base]
        _seed(
            db,
            path=str(tmp_path / f"track_{i:02d}.flac"),
            artist=f"Artist_{i // 2}",
            vec=vec,
            feedback="like" if is_pos else "dislike",
            created_at=f"2026-10-{i + 1:02d} 10:00:00",
            sc_id=5000 + i,
            fingerprint=f"fp-{i:02d}",
        )
    return db


def test_duplikat_gruppierung_ueber_fingerprint_und_positiv_gewinnt(tmp_path: Path):
    db = _seed_balanced(tmp_path, count=20)
    # Track 1 hat fingerprint='fp-01' und war 'dislike' (2026-10-02).
    # Duplikat mit anderer/fehlender sc_id, gleichem fingerprint, neuerem Datum und 'like':
    _seed(
        db,
        path=str(tmp_path / "dup_fp_01.flac"),
        artist="Artist_0",
        vec=[-1.0, -0.8, 0.7, -0.4],
        feedback="like",
        created_at="2026-12-15 10:00:00",
        sc_id=None,
        fingerprint="fp-01",
    )
    # Leere Fingerprints und sc_id=None dürfen NICHT zusammengefasst werden:
    _seed(
        db,
        path=str(tmp_path / "empty_fp_1.flac"),
        artist="Solo_A",
        vec=[1.0, 0.8, -0.7, 0.4],
        feedback="like",
        created_at="2026-12-16 10:00:00",
        sc_id=None,
        fingerprint="",
    )
    _seed(
        db,
        path=str(tmp_path / "empty_fp_2.flac"),
        artist="Solo_B",
        vec=[-1.0, -0.8, 0.7, -0.4],
        feedback="dislike",
        created_at="2026-12-17 10:00:00",
        sc_id=None,
        fingerprint="   ",
    )

    report = evaluate_taste(db, test_ratio=0.2)
    # Ursprünglich 10+ / 10-. fp-01 wechselt durch 'like'-Duplikat zu positiv -> 11+ / 9-,
    # plus 2 leere Fingerprints (1+, 1-) -> 12+ / 10- (nicht doppelt gezählt für fp-01).
    assert report.labeled_pos == 12
    assert report.labeled_neg == 10
    assert (
        report.temporal.train_pos
        + report.temporal.train_neg
        + report.temporal.test_pos
        + report.temporal.test_neg
    ) == 22
    db.close()


def test_artist_split_disjunktheit_normalisiert_und_ohne_artist():
    groups = [
        _TrackGroup(rep_track_id=1, vector=[1.0, 0.0], label=1, artist_norm="dj alpha", sort_ts="2026-01-01"),
        _TrackGroup(rep_track_id=2, vector=[1.0, 0.1], label=1, artist_norm="dj alpha", sort_ts="2026-01-02"),
        _TrackGroup(rep_track_id=3, vector=[-1.0, 0.0], label=0, artist_norm="dj alpha", sort_ts="2026-01-03"),
        _TrackGroup(rep_track_id=4, vector=[1.0, 0.2], label=1, artist_norm="dj beta", sort_ts="2026-01-04"),
        _TrackGroup(rep_track_id=5, vector=[-1.0, -0.1], label=0, artist_norm="dj gamma", sort_ts="2026-01-05"),
        _TrackGroup(rep_track_id=6, vector=[1.0, 0.3], label=1, artist_norm="", sort_ts="2026-01-06"),
        _TrackGroup(rep_track_id=7, vector=[-1.0, -0.2], label=0, artist_norm="", sort_ts="2026-01-07"),
        _TrackGroup(rep_track_id=8, vector=[1.0, 0.4], label=1, artist_norm="dj delta", sort_ts="2026-01-08"),
    ]
    train_a, test_a = _split_unseen_artists(groups, 0.25)
    train_b, test_b = _split_unseen_artists(groups, 0.25)

    # Deterministisch
    assert [g.rep_track_id for g in train_a] == [g.rep_track_id for g in train_b]
    assert [g.rep_track_id for g in test_a] == [g.rep_track_id for g in test_b]
    assert len(train_a) > 0 and len(test_a) > 0

    train_artists = {g.artist_norm for g in train_a if g.artist_norm}
    test_artists = {g.artist_norm for g in test_a if g.artist_norm}
    assert train_artists.isdisjoint(test_artists)


def test_artist_split_normalisiert_gross_klein_und_leerraum(tmp_path: Path):
    db = TrackDB(tmp_path / "artists.db")
    # Nur 2 echte Artists in unterschiedlichen Schreibweisen + Leerzeichen -> nur 2 Artist-Gruppen,
    # wenn Artist A nur positiv und Artist B nur negativ ist, muss der Split als einklassig scheitern.
    for i in range(6):
        _seed(
            db,
            path=str(tmp_path / f"pos_{i}.flac"),
            artist="  Schranz Master " if i % 2 == 0 else "schranz master",
            vec=[1.0, 0.5],
            feedback="like",
            created_at=f"2026-11-{i + 1:02d} 12:00:00",
        )
    for i in range(6):
        _seed(
            db,
            path=str(tmp_path / f"neg_{i}.flac"),
            artist="Other Artist" if i % 2 == 0 else "other artist ",
            vec=[-1.0, -0.5],
            feedback="dislike",
            created_at=f"2026-11-{i + 10:02d} 12:00:00",
        )

    report = evaluate_taste(db, test_ratio=0.25)
    assert report.unseen_artists.ok is False
    assert report.unseen_artists.roc_auc is None
    assert report.unseen_artists.pr_auc is None
    db.close()


def test_einklassen_test_split_und_zu_wenige_train_samples(tmp_path: Path):
    db = TrackDB(tmp_path / "one_class_test.db")
    # Erste 16 Tracks gemischt (8+, 8-), letzte 4 Tracks alle positiv -> zeitlicher Test-Split einklassig
    for i in range(16):
        is_pos = i % 2 == 0
        _seed(
            db,
            path=str(tmp_path / f"m_{i:02d}.flac"),
            artist=f"Mix_{i // 2}",
            vec=[1.0, 0.5] if is_pos else [-1.0, -0.5],
            feedback="like" if is_pos else "dislike",
            created_at=f"2026-10-{i + 1:02d} 10:00:00",
        )
    for i in range(4):
        _seed(
            db,
            path=str(tmp_path / f"tail_{i}.flac"),
            artist=f"Tail_{i}",
            vec=[1.0, 0.5],
            feedback="like",
            created_at=f"2026-11-{i + 1:02d} 10:00:00",
        )

    report = evaluate_taste(db, test_ratio=0.2)
    assert report.temporal.ok is False
    assert "einklassig" in report.temporal.reason
    assert report.temporal.test_pos == 4
    assert report.temporal.test_neg == 0
    assert report.temporal.roc_auc is None
    assert report.temporal.pr_auc is None
    assert report.temporal.precision_at_10 is None
    assert report.temporal.baseline_positive_rate == pytest.approx(1.0)
    assert "Nicht auswertbar" in format_taste_eval(report)
    db.close()


def test_rejected_tracks_aus_abdeckung_ausgeschlossen_und_zeitstempel_reihenfolge(tmp_path: Path):
    db = _seed_balanced(tmp_path, count=20)
    # Rejected Track ohne Embedding zählt nicht in total_tracks
    db.upsert_track(TrackRecord(path=str(tmp_path / "rej.flac"), mtime=0.0, size=10, status="rejected"))
    # Track früh erstellt, aber spätes sc_feedback.updated_at -> landet im zeitlichen Test-Split
    tid = _seed(
        db,
        path=str(tmp_path / "late_fb.flac"),
        artist="LateArtist",
        vec=[1.0, 0.8, -0.7, 0.4],
        feedback=None,
        created_at="2020-01-01 00:00:00",
        sc_id=9999,
    )
    db.db.execute(
        "INSERT INTO sc_feedback (sc_id, url, value, updated_at) VALUES (?, ?, ?, ?)",
        (9999, "https://soundcloud.com/x/late", "like", "2027-01-01 00:00:00"),
    )
    db.db.commit()
    assert tid > 0

    report = evaluate_taste(db, test_ratio=0.2)
    assert report.total_tracks == 21
    assert report.embedded_tracks == 21
    assert report.coverage == pytest.approx(1.0)
    db.close()


def test_metriken_und_ungueltige_test_ratio(tmp_path: Path):
    scored = [(0.9, 1), (0.8, 0), (0.7, 1), (0.2, 0)]
    assert _precision_at_k(scored, 2) == pytest.approx(0.5)
    assert _precision_at_k(scored, 10) == pytest.approx(0.5)
    assert _roc_auc(scored) == pytest.approx(0.75)
    # AP für [(0.9, 1), (0.8, 0), (0.7, 1), (0.2, 0)]: (1/1 + 2/3) / 2 = 5/6
    assert _pr_auc(scored) == pytest.approx(5.0 / 6.0)
    # Gleichstand
    assert _roc_auc([(0.5, 1), (0.5, 0)]) == pytest.approx(0.5)

    db = TrackDB(tmp_path / "empty.db")
    for bad in (0.0, -0.5, 1.0, 1.5, float("nan"), True):
        with pytest.raises(ValueError):
            evaluate_taste(db, test_ratio=bad)
    db.close()


def test_cli_taste_evaluate_text_json_und_veraendert_nichts(tmp_path: Path, monkeypatch, capsys):
    db = _seed_balanced(tmp_path, count=24)
    # Bestehendes Taste-Modell hinterlegen und prüfen, dass --evaluate es nicht anrührt
    existing_model = train_taste_model([([1.0, 0.0, 0.0, 0.0], 1)] * 5 + [([-1.0, 0.0, 0.0, 0.0], 0)] * 5)
    save_taste_model(db, existing_model, "discogs-maest-30s-pw-129e", n_pos=5, n_neg=5, trained_at="2026-10-01 00:00:00")
    before_model = db.db.execute("SELECT * FROM taste_model").fetchall()
    before_scores = db.db.execute("SELECT id, taste_score FROM tracks ORDER BY id").fetchall()
    db.close()

    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    seen_db = tmp_path / "seen.sqlite"
    tracks_db = tmp_path / "tracks.db"
    raw["state"]["db_path"] = str(seen_db)
    raw["state"]["track_db_path"] = str(tracks_db)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    monkeypatch.delenv("SC_DIGGER_CONFIG_LOCAL", raising=False)
    monkeypatch.setattr(main_mod, "install_redacting_logging", lambda *a, **k: None)

    monkeypatch.setattr(
        sys,
        "argv",
        ["sc_digger.main", "taste", "--evaluate", "--test-ratio", "0.25", "--config", str(cfg_path), "--no-telegram"],
    )
    main_mod.cli()
    out_text = capsys.readouterr().out
    assert "ROC-AUC" in out_text
    assert "Zeitlicher Split" in out_text

    monkeypatch.setattr(
        sys,
        "argv",
        ["sc_digger.main", "taste", "--evaluate", "--test-ratio", "0.25", "--json", "--config", str(cfg_path), "--no-telegram"],
    )
    main_mod.cli()
    out_json = capsys.readouterr().out
    parsed = json.loads(out_json)
    assert parsed["embedding_model"] == "discogs-maest-30s-pw-129e"
    assert parsed["labeled_pos"] == 12
    assert parsed["labeled_neg"] == 12
    assert parsed["temporal"]["ok"] is True
    assert parsed["unseen_artists"]["ok"] is True

    # Weder DB noch gespeichertes Modell noch runs verändert
    assert not seen_db.exists()
    with TrackDB(tracks_db) as check_db:
        after_model = check_db.db.execute("SELECT * FROM taste_model").fetchall()
        after_scores = check_db.db.execute("SELECT id, taste_score FROM tracks ORDER BY id").fetchall()
    assert [dict(r) for r in after_model] == [dict(r) for r in before_model]
    assert [tuple(r) for r in after_scores] == [tuple(r) for r in before_scores]
