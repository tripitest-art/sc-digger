import json
import logging
from pathlib import Path

from sc_digger.cues import apply_cue_result
from sc_digger.db import TrackDB, TrackRecord, enqueue_cue_job
from sc_digger.web.db_jobs import finish_job


def test_nur_null_cues_ergeben_false_und_schreiben_nichts(tmp_path: Path, caplog):
    alter_cue = '[{"name": "Drop", "time": 24.0, "type": "cue"}]'
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        rec = db.upsert_track(TrackRecord(path="inbox/null.wav", mtime=1.0, size=1, rb_cues=alter_cue))
        job = enqueue_cue_job(db, rec)
        nur_null = {
            "cues": [
                {"name": "First Kick", "time": 0.0, "type": "cue"},
                {"name": "Drop", "time": -1.0, "type": "cue"},
            ],
            "breakdown_ratio": 0.3,
        }
        with caplog.at_level(logging.WARNING, logger="sc_digger.cues"):
            assert apply_cue_result(db, job.id, nur_null) is False
        zeile = db.get_track_by_id(rec.id)
        assert zeile is not None
        assert zeile.rb_cues == alter_cue
        assert zeile.breakdown_ratio is None
        assert f"Cue-Ergebnis für Job {job.id} ohne verwertbare Cues, nicht übernommen" in caplog.text


def test_gemischte_cues_behalten_echte_zeiten(tmp_path: Path):
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        rec = db.upsert_track(TrackRecord(path="inbox/mix.wav", mtime=1.0, size=1))
        job = enqueue_cue_job(db, rec)
        gemischt = {
            "cues": [
                {"name": "First Kick", "time": 0.5, "type": "cue"},
                {"name": "Drop", "time": 0.0, "type": "cue"},
                {"name": "Drop 2", "time": 64.0, "type": "cue"},
                {"name": "Breakdown", "time": 48.0, "type": "cue"},
            ],
            "breakdown_ratio": 0.15,
        }
        assert apply_cue_result(db, job.id, gemischt) is True
        zeile = db.get_track_by_id(rec.id)
        assert zeile is not None
        assert json.loads(zeile.rb_cues or "[]") == [
            {"name": "First Kick", "time": 0.5, "type": "cue"},
            {"name": "Drop 2", "time": 64.0, "type": "cue"},
            {"name": "Breakdown", "time": 48.0, "type": "cue"},
        ]
        assert zeile.breakdown_ratio == 0.15


def test_apply_cue_result_ohne_cues_schreibt_kein_breakdown_ratio(tmp_path: Path, caplog):
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        rec = db.upsert_track(TrackRecord(path="inbox/leer.wav", mtime=1.0, size=1))
        job = enqueue_cue_job(db, rec)
        with caplog.at_level(logging.WARNING, logger="sc_digger.cues"):
            assert apply_cue_result(db, job.id, {"breakdown_ratio": 0.42}) is False
            assert apply_cue_result(db, job.id, {"cues": None, "breakdown_ratio": 0.42}) is False
        zeile = db.get_track_by_id(rec.id)
        assert zeile is not None
        assert zeile.rb_cues is None
        assert zeile.breakdown_ratio is None
        assert f"Cue-Ergebnis für Job {job.id} ohne verwertbare Cues, nicht übernommen" in caplog.text


def test_gutes_cue_ergebnis_wird_weiterhin_uebernommen(tmp_path: Path):
    pfad = tmp_path / "tracks.sqlite"
    gute_cues = [
        {"name": "First Kick", "time": 1.25, "type": "cue"},
        {"name": "Drop", "time": 32.0, "type": "cue"},
        {"name": "Drop 2", "time": 64.0, "type": "cue"},
        {"name": "Breakdown", "time": 48.0, "type": "cue"},
    ]
    with TrackDB(pfad) as db:
        rec = db.upsert_track(TrackRecord(path=str(tmp_path / "gut.wav"), mtime=1.0, size=1))
        job = enqueue_cue_job(db, rec)

    assert finish_job(
        pfad,
        job.id,
        "completed",
        {"cues": gute_cues, "breakdown_ratio": 0.25},
    ) is True

    with TrackDB(pfad) as db:
        zeile = db.get_track_by_id(rec.id)
        job_row = db.get_job_by_id(job.id)
        assert zeile is not None
        assert json.loads(zeile.rb_cues or "[]") == gute_cues
        assert zeile.breakdown_ratio == 0.25
        assert job_row is not None
        assert job_row.status == "completed"
        assert job_row.error is None
