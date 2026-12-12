"""Tests für Issue #809: requeue --failed (Migration 0026, TrackDB, CLI & Dashboard-Runner)."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sc_digger import main as main_mod
from sc_digger.db import JobStatus, JobType, TrackDB, TrackRecord
from sc_digger.db_migrations import MIGRATIONS, check_migrations
from sc_digger.models import Config
from sc_digger.web.app import create_app
from sc_digger.web.tasks import action_labels, default_runners

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "geheim-requeue-809"
AUTH = ("sc-digger", PASSWORD)


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    return cfg


def test_migration_0026_ist_gueltig_und_fuegt_attempts_hinzu(tmp_path: Path):
    assert check_migrations() == []
    assert MIGRATIONS[-1][0] == 26
    assert MIGRATIONS[-1][1] == "0026_jobs_attempts"

    with TrackDB(tmp_path / "tracks.sqlite") as db:
        t = db.upsert_track(TrackRecord(path="/inbox/a.wav", mtime=1.0, size=100))
        job = db.enqueue_job(t.id, JobType.CUES)
        fetched = db.get_job_by_id(job.id)
        assert fetched is not None
        assert fetched.attempts == 0


def test_requeue_failed_jobs_beachtet_max_attempts_und_filter(tmp_path: Path):
    db_path = tmp_path / "tracks.sqlite"
    with TrackDB(db_path) as db:
        t1 = db.upsert_track(TrackRecord(path="/inbox/1.wav", mtime=1.0, size=100))
        t2 = db.upsert_track(TrackRecord(path="/inbox/2.wav", mtime=2.0, size=100))
        t3 = db.upsert_track(TrackRecord(path="/inbox/3.wav", mtime=3.0, size=100))

        j_cues = db.enqueue_job(t1.id, JobType.CUES)
        db.update_job(j_cues.id, JobStatus.FAILED, error="HIP OOM")

        j_emb = db.enqueue_job(t2.id, JobType.EMBEDDING)
        db.update_job(j_emb.id, JobStatus.FAILED, error="Timeout")

        j_exhausted = db.enqueue_job(t3.id, JobType.CUES)
        db.update_job(j_exhausted.id, JobStatus.FAILED, error="Kaputt")
        db.db.execute("UPDATE jobs SET attempts = 3 WHERE id = ?", (j_exhausted.id,))
        db.db.commit()

        # Dry-Run zählt nur, schreibt nicht
        assert db.requeue_failed_jobs(max_attempts=3, dry_run=True) == 2
        assert db.get_job_by_id(j_cues.id).status == "failed"

        # Job-Typ-Filter
        assert db.requeue_failed_jobs(max_attempts=3, job_type=JobType.CUES) == 1
        cues_after = db.get_job_by_id(j_cues.id)
        assert cues_after.status == "pending"
        assert cues_after.attempts == 1
        assert cues_after.error is None

        # Embedding blieb noch failed; Exhausted (attempts=3 >= 3) bleibt failed
        assert db.get_job_by_id(j_emb.id).status == "failed"
        assert db.get_job_by_id(j_exhausted.id).status == "failed"
        assert db.get_job_by_id(j_exhausted.id).attempts == 3

        # Zweiter Lauf ohne Filter holt nur noch j_emb
        assert db.requeue_failed_jobs(max_attempts=3) == 1
        assert db.get_job_by_id(j_emb.id).status == "pending"
        assert db.get_job_by_id(j_emb.id).attempts == 1
        assert db.get_job_by_id(j_exhausted.id).status == "failed"


def test_requeue_failed_older_than_minutes(tmp_path: Path):
    db_path = tmp_path / "tracks.sqlite"
    with TrackDB(db_path) as db:
        t1 = db.upsert_track(TrackRecord(path="/inbox/old.wav", mtime=1.0, size=100))
        t2 = db.upsert_track(TrackRecord(path="/inbox/new.wav", mtime=2.0, size=100))
        j_old = db.enqueue_job(t1.id, JobType.CUES)
        j_new = db.enqueue_job(t2.id, JobType.CUES)
        db.update_job(j_old.id, JobStatus.FAILED, error="alt")
        db.update_job(j_new.id, JobStatus.FAILED, error="neu")
        db.db.execute(
            "UPDATE jobs SET updated_at = datetime('now', '-120 minutes') WHERE id = ?",
            (j_old.id,),
        )
        db.db.commit()

        assert db.requeue_failed_jobs(older_than_minutes=60) == 1
        assert db.get_job_by_id(j_old.id).status == "pending"
        assert db.get_job_by_id(j_new.id).status == "failed"


def test_cli_requeue_ohne_failed_laesst_failed_unberuehrt(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path)
    wake_calls: list[Config] = []
    monkeypatch.setattr(main_mod, "request_wake_after_enqueue", lambda c: wake_calls.append(c) or True)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        t = db.upsert_track(TrackRecord(path="/inbox/f.wav", mtime=1.0, size=100))
        j = db.enqueue_job(t.id, JobType.CUES)
        db.update_job(j.id, JobStatus.FAILED, error="OOM")

    # Ohne --failed: Altweg fasst failed nicht an
    msg_stale = main_mod.run_requeue_cmd(cfg)
    assert "keine hängenden Jobs" in msg_stale
    assert wake_calls == []
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert db.get_job_by_id(j.id).status == "failed"

    # Mit --failed --dry-run: nennt Anzahl, schreibt nicht, kein Wake
    msg_dry = main_mod.run_requeue_cmd(cfg, failed=True, dry_run=True)
    assert "1" in msg_dry and "Probelauf" in msg_dry
    assert wake_calls == []
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert db.get_job_by_id(j.id).status == "failed"

    # Mit --failed: setzt auf pending und weckt Workstation
    msg_ok = main_mod.run_requeue_cmd(cfg, failed=True)
    assert "1" in msg_ok
    assert len(wake_calls) == 1
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        job = db.get_job_by_id(j.id)
        assert job.status == "pending"
        assert job.attempts == 1


def test_dashboard_runner_und_status_knopf(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(main_mod, "request_wake_after_enqueue", lambda c: True)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        t = db.upsert_track(TrackRecord(path="/inbox/d.wav", mtime=1.0, size=100))
        j = db.enqueue_job(t.id, JobType.CUES)
        db.update_job(j.id, JobStatus.FAILED, error="OOM")

    assert action_labels()["requeue-failed"] == "Fehlgeschlagene Jobs erneut versuchen"

    # Statusseite zeigt den Knopf in der Workstation-Karte bei failed > 0
    client = TestClient(create_app(cfg, password=PASSWORD))
    resp = client.get("/", auth=AUTH)
    assert resp.status_code == 200
    assert 'data-action="requeue-failed"' in resp.text
    assert "Fehlgeschlagene Jobs erneut versuchen" in resp.text

    # Runner ruft dieselbe Funktion wie die CLI auf
    msg = default_runners(cfg)["requeue-failed"]()
    assert "1" in msg
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        assert db.get_job_by_id(j.id).status == "pending"
