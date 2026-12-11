"""UI-Tests für Slice 3: Status-Filter-Tabs & Pipeline-Fortschrittsleiste auf /tracks."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from sc_digger.db import JobStatus, JobType, QualityStatus, TrackDB, TrackRecord, TrackStatus
from sc_digger.models import Config
from sc_digger.output import State
from sc_digger.web.app import create_app
from sc_digger.web.database import save_track_feedback
from sc_digger.web.duplicates_cache import cache_path_for

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "geheim-triage-ui"
AUTH = ("sc-digger", PASSWORD)


def _make_cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    return cfg


def _seed(tmp_path: Path) -> int:
    cfg = _make_cfg(tmp_path)
    tdb = Path(cfg["state"]["track_db_path"])
    sdb = Path(cfg["state"]["db_path"])
    with TrackDB(tdb) as db:
        t1 = db.upsert_track(TrackRecord(
            path="/music/inbox/[2001] Alpha - Ready.flac",
            mtime=1.0,
            size=1000,
            artist="Alpha",
            title="Ready",
            format="flac",
            quality_status=QualityStatus.OK,
            bpm=155.0,
            key_camelot="8A",
            sc_id=2001,
            status=TrackStatus.INBOX,
        ))
        t2 = db.upsert_track(TrackRecord(
            path="/music/inbox/[2002] Beta - BrokenJob.mp3",
            mtime=2.0,
            size=800,
            artist="Beta",
            title="BrokenJob",
            format="mp3",
            quality_status=QualityStatus.OK,
            bpm=154.0,
            key_camelot="9A",
            sc_id=2002,
            status=TrackStatus.INBOX,
        ))
        job = db.enqueue_job(t2.id, JobType.CUES)
        db.update_job(job.id, JobStatus.FAILED, error="allin1 abgestürzt")
        job_id = int(job.id)
    save_track_feedback(tdb, 2001, "like")
    with State(sdb) as st:
        st.mark_rejected(
            SimpleNamespace(id=8888, url="https://soundcloud.com/x/r", title="Bad", artist="X", quality_report=None),
            reason="Cutoff",
            cutoff_hz=15000,
        )
    return job_id


def test_tracks_rendert_alle_fuenf_triage_tabs_und_pipeline_leiste(tmp_path: Path):
    job_id = _seed(tmp_path)
    client = TestClient(create_app(_make_cfg(tmp_path), password=PASSWORD))

    resp = client.get("/tracks", auth=AUTH)
    assert resp.status_code == 200
    html = resp.text

    for label in ("Ungeprüft", "Freigegeben", "In Verarbeitung", "Rekordbox-Ready", "Fehler"):
        assert label in html
    assert 'id="pipeline-bar"' in html
    assert 'id="pipeline-progress"' in html
    assert f'data-job-retry="{job_id}"' in html
    assert "allin1 abgestürzt" in html
    assert "Quarantäne (1)" in html


def test_tracks_triage_tab_filtert_html_und_markiert_aktiven_tab(tmp_path: Path):
    _seed(tmp_path)
    client = TestClient(create_app(_make_cfg(tmp_path), password=PASSWORD))

    resp = client.get("/tracks?triage=approved", auth=AUTH)
    assert resp.status_code == 200
    html = resp.text
    assert "Alpha" in html
    assert 'data-triage-tab="approved"' in html
    assert 'class="triage-tab active" data-triage-tab="approved"' in html

    # Fehler-Tab zeigt den Track mit fehlgeschlagenem Job.
    resp_err = client.get("/tracks?triage=error", auth=AUTH)
    assert resp_err.status_code == 200
    assert "BrokenJob" in resp_err.text
    assert 'class="triage-tab active has-err" data-triage-tab="error"' in resp_err.text


def test_tracks_rendert_qualitaets_spektrum_lufs_duplikat_und_job_badges(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    tdb = Path(cfg["state"]["track_db_path"])
    cues_json = json.dumps([
        {"name": "First Kick", "time": 4.0},
        {"name": "Drop", "time": 32.0},
    ])
    with TrackDB(tdb) as db:
        t = db.upsert_track(TrackRecord(
            path="/music/inbox/[3001] Svetec - Peak.flac",
            mtime=1.0,
            size=1000,
            artist="Svetec",
            title="Peak",
            format="flac",
            bitrate_kbps=950.0,
            cutoff_hz=20400,
            quality_status=QualityStatus.OK,
            quality_details={"codec": "flac", "sample_rate": 44100},
            bpm=155.0,
            key_camelot="8A",
            lufs=-8.5,
            true_peak_dbfs=-0.4,
            loudness_range_lu=4.1,
            duration=272.0,
            rb_cues=cues_json,
            sc_id=3001,
            status=TrackStatus.INBOX,
        ))
        job = db.enqueue_job(t.id, JobType.EMBEDDING)
        db.update_job(job.id, JobStatus.FAILED, error="GPU Timeout")

    cache = cache_path_for(cfg["state"]["db_path"])
    cache.write_text(
        json.dumps({
            "signature": "s",
            "computed_at": "2026-12-11 22:00:00",
            "groups": [{"count": 2, "similarity": 0.93, "tracks": [{"id": t.id}, {"id": 999}]}],
        }),
        encoding="utf-8",
    )

    client = TestClient(create_app(cfg, password=PASSWORD))
    resp = client.get("/tracks", auth=AUTH)
    assert resp.status_code == 200
    html = resp.text

    assert "44.1 kHz" in html
    assert "20.4 kHz" in html
    assert "-8.5 LUFS" in html
    assert "Dup 93%" in html
    assert "2 Cues" in html
    assert "4:32" in html
    assert "embedding ✗" in html
    assert f'data-job-retry="{job.id}"' in html


def test_tracks_rendert_sticky_waveform_cue_pills_und_shortcut_overlay(tmp_path: Path):
    _seed(tmp_path)
    client = TestClient(create_app(_make_cfg(tmp_path), password=PASSWORD))
    resp = client.get("/tracks", auth=AUTH)
    assert resp.status_code == 200
    html = resp.text

    assert 'id="deck-waveform"' in html
    assert 'id="deck-cue-pills"' in html
    assert 'id="shortcut-help-modal"' in html
    assert "window.TriageWaveform" in html
    assert "rateActiveTrack('like')" in html
    assert "rateActiveTrack('later')" in html
    assert "rateActiveTrack('dislike')" in html
    assert "jumpToCue" in html


def test_startseite_verlinkt_triage_und_fehler_retry(tmp_path: Path):
    _seed(tmp_path)
    client = TestClient(create_app(_make_cfg(tmp_path), password=PASSWORD))
    resp = client.get("/", auth=AUTH)
    assert resp.status_code == 200
    assert '/tracks?triage=unreviewed' in resp.text
    assert '/tracks?triage=error' in resp.text



