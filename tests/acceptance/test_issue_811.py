from pathlib import Path

from sc_digger.cues import apply_cue_result
from sc_digger.db import TrackDB, TrackRecord, enqueue_cue_job
from sc_digger.web.db_jobs import finish_job

ALTER_CUE = '[{"name": "First Kick", "time": 12.0, "type": "cue"}]'


def test_leeres_cue_ergebnis_ueberschreibt_nichts(tmp_path: Path):
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        rec = db.upsert_track(TrackRecord(path="inbox/a.wav", mtime=1.0, size=1, rb_cues=ALTER_CUE))
        job = enqueue_cue_job(db, rec)
        assert apply_cue_result(db, job.id, {"cues": [], "breakdown_ratio": 0.0}) is False
        zeile = db.get_track_by_id(rec.id)
        assert zeile is not None
        assert zeile.rb_cues == ALTER_CUE
        assert zeile.breakdown_ratio is None


def test_null_zeiten_werden_nicht_gespeichert(tmp_path: Path):
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        rec = db.upsert_track(TrackRecord(path="inbox/c.wav", mtime=1.0, size=1))
        job = enqueue_cue_job(db, rec)
        gemischt = {"cues": [
            {"name": "First Kick", "time": 0.0, "type": "cue"},
            {"name": "Drop", "time": 20.0, "type": "cue"},
        ]}
        assert apply_cue_result(db, job.id, gemischt) is True
        zeile = db.get_track_by_id(rec.id)
        assert zeile is not None
        assert "Drop" in (zeile.rb_cues or "")
        assert "First Kick" not in (zeile.rb_cues or "")


def test_finish_job_stuft_leere_cues_als_fehler_ein(tmp_path: Path):
    pfad = tmp_path / "tracks.sqlite"
    with TrackDB(pfad) as db:
        rec = db.upsert_track(TrackRecord(path=str(tmp_path / "b.wav"), mtime=1.0, size=1))
        job = enqueue_cue_job(db, rec)
    assert finish_job(pfad, job.id, "completed", {"cues": []}) is True
    with TrackDB(pfad) as db:
        zeile = db.get_job_by_id(job.id)
        assert zeile is not None
        assert zeile.status == "failed"
        assert "keine verwertbaren Cues" in (zeile.error or "")
