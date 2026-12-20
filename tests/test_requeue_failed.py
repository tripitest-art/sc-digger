"""Eigene Tests für requeue --failed: Migration 0026, DB, CLI, Web-Runner und Einzel-Retry (Issue #809)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from sc_digger import main as main_mod
from sc_digger.db import JobStatus, JobType, TrackDB, TrackRecord
from sc_digger.db_migrations import MIGRATIONS
from sc_digger.models import Config
from sc_digger.web.app import create_app
from sc_digger.web.db_jobs import retry_failed_job
from sc_digger.web.tasks import action_labels, default_runners

PASSWORD = "requeue-failed-test-pw"
AUTH = ("sc-digger", PASSWORD)
SAME_ORIGIN = {"origin": "http://testserver", "Content-Type": "application/json"}


def _cfg(tmp_path: Path) -> Config:
    return Config(raw={
        "state": {
            "db_path": str(tmp_path / "seen.sqlite"),
            "track_db_path": str(tmp_path / "tracks.sqlite"),
            "health_db_path": str(tmp_path / "seen.sqlite"),
        },
        "download": {
            "inbox_dir": str(tmp_path / "inbox"),
            "collection_dir": str(tmp_path / "collection"),
        },
        "gpu_wake": {"trigger_on_enqueue": False},
    })


def _seed_job(
    db: TrackDB,
    path: str,
    *,
    job_type: JobType = JobType.CUES,
    status: str = JobStatus.FAILED.value,
    attempts: int = 0,
    error: str | None = "HIP out of memory",
    result: dict | None = None,
    minutes_ago: int | None = None,
) -> int:
    track = db.upsert_track(TrackRecord(path=path, mtime=1.0, size=1024, status="inbox"))
    assert track.id is not None
    job = db.enqueue_job(track.id, job_type)
    assert job.id is not None
    jid = job.id
    r_json = json.dumps(result) if result is not None else None
    if minutes_ago is None:
        db.db.execute(
            "UPDATE jobs SET status = ?, error = ?, result = ?, attempts = ? WHERE id = ?",
            (status, error, r_json, attempts, jid),
        )
    else:
        db.db.execute(
            "UPDATE jobs SET status = ?, error = ?, result = ?, attempts = ?, "
            "updated_at = datetime('now', ?) WHERE id = ?",
            (status, error, r_json, attempts, f"-{int(minutes_ago)} minutes", jid),
        )
    db.db.commit()
    return jid


def test_migration_0026_legt_attempts_spalte_an_und_laedt_jobrecord(tmp_path: Path):
    versions = {v: name for v, name, _ in MIGRATIONS}
    assert versions.get(26) == "0026_job_attempts"

    db_path = tmp_path / "tracks.sqlite"
    with TrackDB(db_path) as db:
        cols = {
            row["name"]: row for row in db.db.execute("PRAGMA table_info(jobs)").fetchall()
        }
        assert "attempts" in cols
        assert cols["attempts"]["notnull"] == 1
        assert str(cols["attempts"]["dflt_value"]) == "0"

        tid = db.upsert_track(TrackRecord(path=str(tmp_path / "t.flac"), mtime=1.0, size=1024, status="inbox")).id
        assert tid is not None
        job = db.enqueue_job(tid, JobType.CUES)
        assert job.attempts == 0


def test_migration_0026_auf_bestehender_db_vor_migration_26(tmp_path: Path):
    db_path = tmp_path / "legacy.sqlite"
    # DB ohne Migration 26 simulieren
    bis_25 = [m for m in MIGRATIONS if m[0] <= 25]
    conn = sqlite3.connect(db_path)
    from sc_digger.db_migrations import _apply_migrations
    _apply_migrations(conn, bis_25)
    conn.execute(
        "INSERT INTO tracks (path, mtime, size, status) VALUES (?, 1.0, 1024, 'inbox')",
        (str(tmp_path / "alt.flac"),),
    )
    tid = conn.execute("SELECT id FROM tracks").fetchone()[0]
    conn.execute(
        "INSERT INTO jobs (track_id, job_type, status, error) VALUES (?, 'cues', 'failed', 'alt')",
        (tid,),
    )
    conn.commit()
    conn.close()

    with TrackDB(db_path) as db:
        job = db.get_job_by_id(1)
        assert job is not None
        assert job.attempts == 0


def test_requeue_failed_jobs_grenze_status_und_felder(tmp_path: Path):
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        j_ok0 = _seed_job(db, str(tmp_path / "a.flac"), attempts=0, result={"old": 1})
        j_ok2 = _seed_job(db, str(tmp_path / "b.flac"), attempts=2, error="timeout")
        j_limit = _seed_job(db, str(tmp_path / "c.flac"), attempts=3, error="kaputt")
        j_over = _seed_job(db, str(tmp_path / "d.flac"), attempts=5, error="kaputt")
        j_pend = _seed_job(db, str(tmp_path / "e.flac"), status="pending", attempts=0, error=None)
        j_run = _seed_job(db, str(tmp_path / "f.flac"), status="running", attempts=0, error=None)
        j_done = _seed_job(db, str(tmp_path / "g.flac"), status="completed", attempts=1, error=None)

        assert db.requeue_failed_jobs(max_attempts=3) == 2

        for jid, expected_attempts in ((j_ok0, 1), (j_ok2, 3)):
            job = db.get_job_by_id(jid)
            assert job is not None
            assert job.status == "pending"
            assert job.attempts == expected_attempts
            assert job.error is None
            assert job.result is None

        # Ab max_attempts bleibt Status failed
        assert db.get_job_by_id(j_limit).status == "failed"
        assert db.get_job_by_id(j_limit).attempts == 3
        assert db.get_job_by_id(j_over).status == "failed"
        assert db.get_job_by_id(j_over).attempts == 5

        # Andere Status bleiben unberührt
        assert db.get_job_by_id(j_pend).status == "pending"
        assert db.get_job_by_id(j_run).status == "running"
        assert db.get_job_by_id(j_done).status == "completed"


def test_requeue_failed_jobs_older_than_minutes_und_dry_run(tmp_path: Path):
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        j_alt = _seed_job(db, str(tmp_path / "alt.flac"), job_type=JobType.CUES, attempts=0, minutes_ago=90)
        j_jung = _seed_job(db, str(tmp_path / "jung.flac"), job_type=JobType.CUES, attempts=0, minutes_ago=5)
        j_emb = _seed_job(db, str(tmp_path / "emb.flac"), job_type=JobType.EMBEDDING, attempts=0, minutes_ago=90)

        assert db.requeue_failed_jobs(older_than_minutes=30, dry_run=True) == 2
        assert db.requeue_failed_jobs(job_type="cues", older_than_minutes=30, dry_run=True) == 1
        assert db.get_job_by_id(j_alt).status == "failed"
        assert db.get_job_by_id(j_alt).attempts == 0

        assert db.requeue_failed_jobs(job_type="cues", older_than_minutes=30) == 1
        assert db.get_job_by_id(j_alt).status == "pending"
        assert db.get_job_by_id(j_alt).attempts == 1
        assert db.get_job_by_id(j_jung).status == "failed"
        assert db.get_job_by_id(j_emb).status == "failed"


def test_run_requeue_cmd_wake_nur_bei_echten_treffern(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path)
    wake_calls: list[object] = []
    monkeypatch.setattr(main_mod, "request_wake_after_enqueue", lambda c: wake_calls.append(c) or True)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _seed_job(db, str(tmp_path / "a.flac"), attempts=3)

    # Keine passenden Jobs -> kein Weckruf
    out_none = main_mod.run_requeue_cmd(cfg, failed=True, max_attempts=3)
    assert "keine fehlgeschlagenen Jobs" in out_none
    assert wake_calls == []

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _seed_job(db, str(tmp_path / "b.flac"), attempts=0)

    # Dry-Run -> kein Weckruf
    out_dry = main_mod.run_requeue_cmd(cfg, failed=True, dry_run=True)
    assert "1" in out_dry
    assert wake_calls == []

    # Echter Lauf -> genau ein Weckruf
    out_real = main_mod.run_requeue_cmd(cfg, failed=True)
    assert "1" in out_real
    assert wake_calls == [cfg]


def test_cli_requeue_flags_und_unveraenderter_altweg(monkeypatch):
    calls: list[dict] = []

    def fake_requeue(cfg, **kwargs):
        calls.append(kwargs)
        return ""

    monkeypatch.setattr(main_mod, "run_requeue_cmd", fake_requeue)
    monkeypatch.setattr(main_mod, "install_redacting_logging", lambda *a, **k: None)
    monkeypatch.setattr(Config, "load", classmethod(lambda cls, *a, **k: cls({})))
    monkeypatch.setattr(main_mod, "run_locked", lambda cfg, mode, fn, **kw: fn() or True)

    monkeypatch.setattr("sys.argv", ["sc-digger", "requeue"])
    main_mod.cli()
    assert calls[-1] == {"timeout_minutes": None}

    monkeypatch.setattr("sys.argv", [
        "sc-digger", "requeue", "--failed", "--max-attempts", "5", "--job-type", "cues", "--dry-run"
    ])
    main_mod.cli()
    assert calls[-1] == {
        "failed": True,
        "max_attempts": 5,
        "job_type": "cues",
        "dry_run": True,
    }


def test_web_runner_requeue_failed_und_label(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path)
    assert "requeue-failed" in action_labels()
    assert action_labels()["requeue-failed"] == "Fehlgeschlagene Jobs erneut versuchen"

    wake_calls: list[object] = []
    monkeypatch.setattr(main_mod, "request_wake_after_enqueue", lambda c: wake_calls.append(c) or True)

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        jid = _seed_job(db, str(tmp_path / "web.flac"), attempts=0)

    msg = default_runners(cfg)["requeue-failed"]()
    assert "1" in msg
    assert wake_calls == [cfg]

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        job = db.get_job_by_id(jid)
        assert job is not None
        assert job.status == "pending"
        assert job.attempts == 1


def test_retry_failed_job_und_api_route_wecken_und_zaehlen_attempts(tmp_path: Path, monkeypatch):
    cfg = _cfg(tmp_path)
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        jid1 = _seed_job(db, str(tmp_path / "r1.flac"), attempts=1, error="err1", result={"x": 1})
        jid2 = _seed_job(db, str(tmp_path / "r2.flac"), attempts=3, error="err2")

    res1 = retry_failed_job(cfg["state"]["track_db_path"], jid1)
    assert res1 is not None
    assert res1["status"] == "pending"
    assert res1["attempts"] == 2
    assert res1["error"] is None
    assert res1["result"] is None

    wake_calls: list[object] = []
    monkeypatch.setattr("sc_digger.web.routes.jobs.request_wake_after_enqueue", lambda c: wake_calls.append(c) or True)

    client = TestClient(create_app(cfg, password=PASSWORD))
    resp = client.post(f"/api/jobs/{jid2}/retry", headers=SAME_ORIGIN, auth=AUTH)
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["job"]["attempts"] == 4
    assert data["job"]["status"] == "pending"
    assert wake_calls == [cfg]

    # Unbekannter/nicht-failed Job -> 404 und kein Weckruf
    wake_calls.clear()
    resp_404 = client.post("/api/jobs/999999/retry", headers=SAME_ORIGIN, auth=AUTH)
    assert resp_404.status_code == 404
    assert wake_calls == []


def test_statusseite_zeigt_requeue_failed_knopf_nur_bei_failed_jobs(tmp_path: Path):
    cfg = _cfg(tmp_path)
    client = TestClient(create_app(cfg, password=PASSWORD))

    # Ohne failed-Jobs kein Knopf
    html_clean = client.get("/", auth=AUTH).text
    assert 'id="requeue-failed"' not in html_clean

    # Mit failed-Job erscheint der Knopf in der Workstation-Karte
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _seed_job(db, str(tmp_path / "fail.flac"), attempts=0)

    html_failed = client.get("/", auth=AUTH).text
    assert 'id="requeue-failed"' in html_failed
    assert "Fehlgeschlagene Jobs erneut versuchen" in html_failed
    assert "/api/maintenance/requeue-failed" in html_failed
