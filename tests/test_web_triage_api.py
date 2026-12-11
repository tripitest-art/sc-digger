"""Unit- und API-Tests für Slice 1 des Triage-Upgrades (Datenbasis, Filter-Tabs, Job-Retry, Pipeline-Summary)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from sc_digger.db import JobStatus, JobType, QualityStatus, TrackDB, TrackRecord, TrackStatus
from sc_digger.models import Config
from sc_digger.output import State
from sc_digger.web.app import create_app
from sc_digger.web.database import (
    query_tracks,
    query_triage_counts,
    retry_failed_job,
    save_track_feedback,
)
from sc_digger.web.duplicates_cache import cache_path_for

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "geheim-triage-s1"
AUTH = ("sc-digger", PASSWORD)
SAME_ORIGIN = {"origin": "http://testserver"}


def _make_cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    return cfg


def _client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(_make_cfg(tmp_path), password=PASSWORD))


def _seed_triage_db(tmp_path: Path) -> dict[str, int]:
    """Legt repräsentative Tracks für alle 5 Triage-Tabs sowie einen Quarantäne-Eintrag an."""
    cfg = _make_cfg(tmp_path)
    track_db_path = Path(cfg["state"]["track_db_path"])
    state_db_path = Path(cfg["state"]["db_path"])

    cues_json = json.dumps([
        {"name": "Drop", "time": 32.5, "type": "hot", "num": 1},
        {"name": "First Kick", "time": 4.0, "type": "memory"},
    ])

    with TrackDB(track_db_path) as db:
        t_unreviewed = db.upsert_track(TrackRecord(
            path="/music/inbox/[1001] Artist A - Unreviewed.flac",
            mtime=1.0,
            size=1000,
            artist="Artist A",
            title="Unreviewed",
            format="flac",
            bitrate_kbps=950.0,
            cutoff_hz=21200,
            quality_status=QualityStatus.OK,
            quality_details={"codec": "flac", "sample_rate": 44100},
            bpm=154.0,
            key_camelot="8A",
            lufs=-8.5,
            true_peak_dbfs=-0.3,
            loudness_range_lu=4.2,
            duration=272.0,
            rb_cues=cues_json,
            sc_id=1001,
            status=TrackStatus.INBOX,
        ))
        t_approved = db.upsert_track(TrackRecord(
            path="/music/inbox/[1002] Artist B - Approved.wav",
            mtime=2.0,
            size=2000,
            artist="Artist B",
            title="Approved",
            format="wav",
            bitrate_kbps=1411.0,
            quality_status=QualityStatus.OK,
            bpm=156.0,
            key_camelot="9A",
            lufs=-8.4,
            duration=240.0,
            sc_id=1002,
            status=TrackStatus.INBOX,
        ))
        t_processing = db.upsert_track(TrackRecord(
            path="/music/inbox/[1003] Artist C - Processing.mp3",
            mtime=3.0,
            size=500,
            artist="Artist C",
            title="Processing",
            format="mp3",
            bitrate_kbps=320.0,
            quality_status=QualityStatus.OK,
            bpm=152.0,
            key_camelot="7A",
            sc_id=1003,
            status=TrackStatus.INBOX,
        ))
        job_proc = db.enqueue_job(t_processing.id, JobType.CUES)

        t_failed_job = db.upsert_track(TrackRecord(
            path="/music/inbox/[1004] Artist D - FailedJob.mp3",
            mtime=4.0,
            size=600,
            artist="Artist D",
            title="FailedJob",
            format="mp3",
            bitrate_kbps=320.0,
            quality_status=QualityStatus.OK,
            bpm=155.0,
            key_camelot="10A",
            sc_id=1004,
            status=TrackStatus.INBOX,
        ))
        job_fail = db.enqueue_job(t_failed_job.id, JobType.EMBEDDING)
        db.update_job(job_fail.id, JobStatus.FAILED, error="OOM auf GPU")

        t_rejected = db.upsert_track(TrackRecord(
            path="/music/rejected/[1005] Fake - Cutoff.mp3",
            mtime=5.0,
            size=300,
            artist="Fake",
            title="Cutoff",
            format="mp3",
            cutoff_hz=15200,
            quality_status=QualityStatus.FAKE_TRANSCODE,
            sc_id=1005,
            status=TrackStatus.REJECTED,
        ))

    save_track_feedback(track_db_path, 1002, "like")

    with State(state_db_path) as st:
        st.mark_rejected(
            SimpleNamespace(
                id=9999,
                url="https://soundcloud.com/x/q",
                title="Quarantäne Track",
                artist="Q Artist",
                quality_report=None,
            ),
            reason="Spektrum-Cutoff",
            cutoff_hz=15100,
        )

    return {
        "unreviewed": int(t_unreviewed.id),
        "approved": int(t_approved.id),
        "processing": int(t_processing.id),
        "failed_job_track": int(t_failed_job.id),
        "rejected": int(t_rejected.id),
        "job_proc": int(job_proc.id),
        "job_fail": int(job_fail.id),
    }


def test_query_tracks_liefert_qualitaet_cues_jobs_und_duplikat_cache(tmp_path: Path):
    ids = _seed_triage_db(tmp_path)
    cfg = _make_cfg(tmp_path)
    cache = cache_path_for(cfg["state"]["db_path"])
    cache.write_text(
        json.dumps({
            "signature": "sig",
            "computed_at": "2026-12-11 20:00:00",
            "groups": [
                {
                    "count": 2,
                    "similarity": 0.94,
                    "tracks": [
                        {"id": ids["unreviewed"], "artist": "Artist A"},
                        {"id": ids["approved"], "artist": "Artist B"},
                    ],
                }
            ],
        }),
        encoding="utf-8",
    )

    res = query_tracks(cfg["state"]["track_db_path"], duplicate_cache_path=cache)
    by_id = {item["id"]: item for item in res.items}

    t1 = by_id[ids["unreviewed"]]
    assert t1["lufs"] == pytest.approx(-8.5)
    assert t1["true_peak_dbfs"] == pytest.approx(-0.3)
    assert t1["loudness_range_lu"] == pytest.approx(4.2)
    assert t1["duration"] == pytest.approx(272.0)
    assert t1["quality_details"] == {"codec": "flac", "sample_rate": 44100}
    # Cues werden nach Zeit sortiert ausgeliefert.
    assert [c["name"] for c in t1["cues"]] == ["First Kick", "Drop"]
    assert [c["time"] for c in t1["cues"]] == [4.0, 32.5]
    assert t1["pipeline_state"] == "ready"
    assert t1["duplicate_count"] == 1
    assert t1["duplicate_score"] == pytest.approx(0.94)

    t_proc = by_id[ids["processing"]]
    assert t_proc["pipeline_state"] == "processing"
    assert len(t_proc["jobs"]) == 1
    assert t_proc["jobs"][0]["job_type"] == "cues"
    assert t_proc["jobs"][0]["status"] == "pending"

    t_err = by_id[ids["failed_job_track"]]
    assert t_err["pipeline_state"] == "error"
    assert t_err["jobs"][0]["error"] == "OOM auf GPU"


def test_triage_filter_tabs_und_zaehler(tmp_path: Path):
    ids = _seed_triage_db(tmp_path)
    cfg = _make_cfg(tmp_path)
    tdb = cfg["state"]["track_db_path"]
    sdb = cfg["state"]["db_path"]

    counts = query_triage_counts(tdb, sdb)
    assert counts["all"] == 5
    assert counts["unreviewed"] == 3  # unreviewed, processing, failed_job_track (alle inbox ohne Feedback)
    assert counts["approved"] == 1
    assert counts["processing"] == 1
    assert counts["ready"] == 2       # unreviewed + approved (beide ok, BPM+Key, keine offenen/failed Jobs)
    assert counts["error"] == 2       # failed_job_track + rejected
    assert counts["quarantine"] == 1

    assert [t["id"] for t in query_tracks(tdb, triage="approved").items] == [ids["approved"]]
    assert [t["id"] for t in query_tracks(tdb, triage="processing").items] == [ids["processing"]]
    assert {t["id"] for t in query_tracks(tdb, triage="ready").items} == {ids["unreviewed"], ids["approved"]}
    assert {t["id"] for t in query_tracks(tdb, triage="error").items} == {ids["failed_job_track"], ids["rejected"]}
    # Unbekannter Triage-Wert wirft nicht und liefert die ungefilterte Liste.
    assert query_tracks(tdb, triage="unbekannt").total == 5


def test_api_tracks_unterstuetzt_triage_filter(tmp_path: Path):
    ids = _seed_triage_db(tmp_path)
    client = _client(tmp_path)

    resp = client.get("/api/tracks?triage=error", auth=AUTH)
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 2
    assert {item["id"] for item in data["items"]} == {ids["failed_job_track"], ids["rejected"]}


def test_api_job_retry_setzt_failed_job_auf_pending(tmp_path: Path):
    ids = _seed_triage_db(tmp_path)
    client = _client(tmp_path)

    # Pending-Job darf nicht retried werden -> 404
    r_pend = client.post(f"/api/jobs/{ids['job_proc']}/retry", headers=SAME_ORIGIN, auth=AUTH)
    assert r_pend.status_code == 404

    # Fremde Origin wird abgewiesen (CSRF) -> 403
    r_csrf = client.post(
        f"/api/jobs/{ids['job_fail']}/retry",
        headers={"origin": "https://evil.example"},
        auth=AUTH,
    )
    assert r_csrf.status_code == 403

    # Failed-Job wird atomar auf pending zurückgesetzt und error geleert
    r_ok = client.post(f"/api/jobs/{ids['job_fail']}/retry", headers=SAME_ORIGIN, auth=AUTH)
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ok"] is True
    assert body["job"]["id"] == ids["job_fail"]
    assert body["job"]["status"] == "pending"
    assert body["job"]["error"] is None

    # Activity-Log wurde geschrieben
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        entries = db.list_activity(limit=10)
        assert any(e.action == "job_retry" and e.sc_id == 1004 for e in entries)


def test_api_pipeline_summary_liefert_jobs_fehler_und_triage_counts(tmp_path: Path):
    ids = _seed_triage_db(tmp_path)
    client = _client(tmp_path)

    resp = client.get("/api/pipeline/summary", auth=AUTH)
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["jobs"]["pending"] == 1
    assert data["jobs"]["failed"] == 1
    assert len(data["failed_jobs"]) == 1
    assert data["failed_jobs"][0]["id"] == ids["job_fail"]
    assert data["failed_jobs"][0]["artist"] == "Artist D"
    assert data["failed_jobs"][0]["error"] == "OOM auf GPU"
    assert data["triage_counts"]["error"] == 2
    assert data["triage_counts"]["quarantine"] == 1


def test_fehlende_db_wirft_nie_und_legt_nichts_an(tmp_path: Path):
    missing_tdb = tmp_path / "missing_tracks.sqlite"
    missing_sdb = tmp_path / "missing_seen.sqlite"

    assert query_triage_counts(missing_tdb, missing_sdb) == {
        "unreviewed": 0,
        "approved": 0,
        "processing": 0,
        "ready": 0,
        "error": 0,
        "quarantine": 0,
        "all": 0,
    }
    assert retry_failed_job(missing_tdb, 1) is None
    assert not missing_tdb.exists()
    assert not missing_sdb.exists()

    client = _client(tmp_path)
    assert client.get("/api/pipeline/summary", auth=AUTH).status_code == 200
    assert client.post("/api/jobs/1/retry", headers=SAME_ORIGIN, auth=AUTH).status_code == 404
    assert not missing_tdb.exists()
