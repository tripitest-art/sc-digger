from pathlib import Path

from sc_digger.db import JobStatus, JobType, TrackDB, TrackRecord
from sc_digger.db_migrations import MIGRATIONS
from sc_digger.main import run_requeue_cmd


def _make_cfg(tmp_path: Path) -> dict:
    return {
        "state": {"track_db_path": str(tmp_path / "tracks.db")},
        "gpu_wake": {"trigger_on_enqueue": False},
    }


def _seed_failed_job(
    db: TrackDB,
    path: str,
    job_type: JobType = JobType.CUES,
    attempts: int = 0,
) -> int:
    rec = db.upsert_track(TrackRecord(path=path, mtime=0.0, size=100, status="inbox"))
    assert rec.id is not None
    job = db.enqueue_job(rec.id, job_type)
    assert job.id is not None
    jid = job.id
    db.db.execute(
        "UPDATE jobs SET status = ?, error = ?, attempts = ? WHERE id = ?",
        (JobStatus.FAILED.value, "HIP out of memory", attempts, jid),
    )
    db.db.commit()
    return jid


def test_migration_0026_vorhanden():
    versions = {v: name for v, name, _ in MIGRATIONS}
    assert versions.get(26) == "0026_job_attempts"


def test_requeue_failed_respektiert_max_attempts_und_dry_run(tmp_path: Path):
    db = TrackDB(tmp_path / "tracks.db")
    j_ok = _seed_failed_job(db, str(tmp_path / "a.flac"), JobType.CUES, attempts=0)
    j_limit = _seed_failed_job(db, str(tmp_path / "b.flac"), JobType.CUES, attempts=3)
    j_other = _seed_failed_job(db, str(tmp_path / "c.flac"), JobType.EMBEDDING, attempts=1)

    # Dry-Run zählt, schreibt aber nicht
    assert db.requeue_failed_jobs(max_attempts=3, dry_run=True) == 2
    row_ok = db.db.execute("SELECT status, attempts, error FROM jobs WHERE id = ?", (j_ok,)).fetchone()
    assert row_ok["status"] == "failed"
    assert row_ok["attempts"] == 0

    # Filter nach job_type setzt nur CUES unterhalb der Grenze zurück
    assert db.requeue_failed_jobs(max_attempts=3, job_type=JobType.CUES) == 1
    row_ok = db.db.execute("SELECT status, attempts, error FROM jobs WHERE id = ?", (j_ok,)).fetchone()
    row_limit = db.db.execute("SELECT status, attempts FROM jobs WHERE id = ?", (j_limit,)).fetchone()
    row_other = db.db.execute("SELECT status, attempts FROM jobs WHERE id = ?", (j_other,)).fetchone()

    assert row_ok["status"] == "pending"
    assert row_ok["attempts"] == 1
    assert row_ok["error"] is None
    assert row_limit["status"] == "failed"
    assert row_limit["attempts"] == 3
    assert row_other["status"] == "failed"
    db.close()


def test_run_requeue_cmd_altweg_unveraendert_und_failed_modus(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    db = TrackDB(tmp_path / "tracks.db")
    jid = _seed_failed_job(db, str(tmp_path / "d.flac"), JobType.CUES, attempts=0)
    db.close()

    # Ohne failed=True bleiben failed-Jobs unberührt
    out_stale = run_requeue_cmd(cfg)
    assert "keine hängenden Jobs" in out_stale
    db = TrackDB(tmp_path / "tracks.db")
    assert db.db.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()["status"] == "failed"
    db.close()

    # Mit failed=True und dry_run=True bleibt Status failed
    out_dry = run_requeue_cmd(cfg, failed=True, dry_run=True)
    assert "1" in out_dry
    db = TrackDB(tmp_path / "tracks.db")
    assert db.db.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()["status"] == "failed"
    db.close()

    # Mit failed=True wird Job zurückgesetzt
    out_real = run_requeue_cmd(cfg, failed=True, max_attempts=3)
    assert "1" in out_real
    db = TrackDB(tmp_path / "tracks.db")
    row = db.db.execute("SELECT status, attempts FROM jobs WHERE id = ?", (jid,)).fetchone()
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    db.close()
