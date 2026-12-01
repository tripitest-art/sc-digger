"""Regressionstests für die behobenen Bugs aus dem Projekt-Audit."""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from fastapi.testclient import TestClient

from sc_digger import audit, bot, cloud, dj_export, main, organize, output, pipeline, quality, stats
from sc_digger.db import QualityStatus, TrackDB
from sc_digger.models import Config, DownloadKind, Track
from sc_digger.soundcloud import SoundCloudClient
from sc_digger.web.app import create_app
from sc_digger.web.common import FailureTracker
from sc_digger.web.database import _set_builder_entries


def _web_cfg(tmp_path: Path) -> Config:
    return Config(
        {
            "search": {"tags": ["schranz"], "max_age_days": 7, "limit_per_tag": 10},
            "scoring": {"min_score": 0, "top_n": 10, "weights": {}},
            "download": {
                "inbox_dir": str(tmp_path / "inbox"),
                "collection_dir": str(tmp_path / "collection"),
            },
            "state": {
                "db_path": str(tmp_path / "seen.sqlite"),
                "track_db_path": str(tmp_path / "tracks.sqlite"),
            },
            "preview": {"stream_enabled": False},
        }
    )


def _make_track(**overrides) -> Track:
    defaults = dict(
        id=1,
        title="Track",
        url="https://soundcloud.com/a/t",
        artist="Artist",
        artist_url="https://soundcloud.com/a",
        created_at="2026-12-01T00:00:00Z",
        duration_ms=300_000,
        genre="Schranz",
        tags=[],
        description="",
        bpm=150.0,
        plays=100,
        likes=10,
        reposts=1,
        comments=0,
        downloadable=False,
        has_downloads_left=False,
        purchase_url=None,
        purchase_title=None,
    )
    defaults.update(overrides)
    return Track(**defaults)


def test_run_intake_cli_passes_list_to_send_telegram(tmp_path: Path):
    cfg = _web_cfg(tmp_path)
    with patch("sc_digger.main.run_intake", return_value=["Track A", "Track B"]), \
         patch("sc_digger.main.send_telegram") as mock_send, \
         patch("sc_digger.main.write_rekordbox_xml_logged"):
        count = main.run_intake_cli(cfg, dry_run=False, no_telegram=False)
    assert count == 2
    mock_send.assert_called_once_with(cfg, ["Track A\nTrack B"])


def test_db_digest_imports_without_circular_error():
    proc = subprocess.run(
        [sys.executable, "-c", "import sc_digger.web.db_digest; print('OK')"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_tracks_html_similar_panel_avoids_innerhtml():
    html_text = (Path(__file__).resolve().parent.parent / "sc_digger" / "web" / "templates" / "tracks.html").read_text(encoding="utf-8")
    start = html_text.index("async function showSimilarTracks")
    end = html_text.index("async function addTrackTag")
    fn_body = html_text[start:end]
    assert "panel.innerHTML = html" not in fn_body
    assert "err.message" in fn_body and "errDiv.textContent" in fn_body
    assert "item.artist" in fn_body and "strongArtist.textContent" in fn_body


def test_audit_report_html_route(tmp_path: Path):
    cfg = _web_cfg(tmp_path)
    app = create_app(cfg, password="secret")
    with TestClient(app) as client:
        assert client.get("/audit-report.html").status_code == 401
        assert client.get("/audit-report.html", auth=("admin", "secret")).status_code == 404
        (tmp_path / "audit-report.html").write_text("<html><body>OK</body></html>", encoding="utf-8")
        r = client.get("/api/audit/report", auth=("admin", "secret"))
        assert r.status_code == 200
        assert "OK" in r.text


def test_calculate_stats_does_not_create_missing_dbs(tmp_path: Path):
    state_db = tmp_path / "missing_state.sqlite"
    track_db = tmp_path / "missing_track.sqlite"
    res = stats.calculate_stats(str(state_db), str(track_db))
    assert res.runs_total == 0
    assert not state_db.exists()
    assert not track_db.exists()


def test_audio_routes_do_not_create_missing_track_db(tmp_path: Path):
    cfg = _web_cfg(tmp_path)
    track_db = Path(cfg["state"]["track_db_path"])
    app = create_app(cfg, password="secret")
    with TestClient(app) as client:
        r1 = client.get("/api/audio/1", auth=("admin", "secret"))
        r2 = client.get("/api/jobs/1/audio", auth=("admin", "secret"))
    assert r1.status_code == 404
    assert r2.status_code == 404
    assert not track_db.exists()


def test_job_complete_rejects_non_dict_result(tmp_path: Path):
    cfg = _web_cfg(tmp_path)
    app = create_app(cfg, password="secret")
    with TestClient(app) as client:
        resp = client.post(
            "/api/jobs/1/complete",
            json={"status": "completed", "result": ["not", "a", "dict"]},
            auth=("admin", "secret"),
        )
    assert resp.status_code == 400


def test_set_builder_rejects_bool_and_handles_many_ids(tmp_path: Path):
    cfg = _web_cfg(tmp_path)
    track_db = Path(cfg["state"]["track_db_path"])
    with TrackDB(track_db) as db:
        db.db.execute(
            "INSERT INTO tracks (profile_id, path, mtime, size, artist, title, bpm, key_camelot, status) "
            "VALUES ('default', '/tmp/a.mp3', 1.0, 100, 'A', 'T', 150.0, '8A', 'inbox')"
        )
        db.db.commit()
    entries = _set_builder_entries(track_db, track_ids=list(range(1, 1205)))
    assert len(entries) == 1

    app = create_app(cfg, password="secret")
    with TestClient(app) as client:
        resp = client.post(
            "/api/set-builder",
            json={"track_ids": [True, 1]},
            auth=("admin", "secret"),
        )
    assert resp.status_code == 400


def test_failure_tracker_prunes_stale_entries():
    now = [1000.0]
    tracker = FailureTracker(clock=lambda: now[0], window_seconds=10.0, lockout_seconds=20.0)
    for i in range(300):
        tracker.fail(f"ip-{i}")
    now[0] = 2000.0
    tracker.fail("ip-fresh")
    assert len(tracker._failures) == 1


def test_soundcloud_handles_invalid_and_naive_created_at():
    sc = SoundCloudClient(request_delay=0.0)
    raw_tracks = [
        {"id": 1, "kind": "track", "title": "Missing", "permalink_url": "https://soundcloud.com/a/1", "user": {"username": "A"}},
        {"id": 2, "kind": "track", "title": "Null", "permalink_url": "https://soundcloud.com/a/2", "created_at": None, "user": {"username": "A"}},
        {"id": 3, "kind": "track", "title": "Naive", "permalink_url": "https://soundcloud.com/a/3", "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "user": {"username": "A"}},
    ]
    with patch.object(sc, "_paginate", return_value=raw_tracks):
        res = sc.search_tag("schranz", max_age_days=7, limit=10)
    assert len(res) == 1 and res[0].id == 3


def test_download_cloud_closes_owned_session(tmp_path: Path):
    t = _make_track(download_link="https://www.dropbox.com/s/abc/test.wav?dl=0")
    mock_sess = MagicMock()
    mock_sess.get.side_effect = RuntimeError("boom")
    with patch("sc_digger.cloud.requests.Session", return_value=mock_sess):
        res = cloud.download_cloud(t, tmp_path)
    assert res is None
    mock_sess.close.assert_called_once()


def test_tag_m4a_does_not_write_literal_none(tmp_path: Path):
    fake_audio = MagicMock()
    fake_audio.tags = {}
    with patch("mutagen.mp4.MP4", return_value=fake_audio):
        organize._tag_m4a(
            tmp_path / "x.m4a",
            title="Title",
            artist="Artist",
            genre="Schranz",
            key_name="Am",
            comment=None,
        )
    assert fake_audio.__setitem__.call_args_list[-1][0] == ("\xa9cmt", ["Key: Am"])


def test_dj_export_analyze_folder_preserves_confidence(tmp_path: Path):
    audio_file = tmp_path / "track.mp3"
    audio_file.write_bytes(b"0")
    fake_analysis = {
        "bpm": 152.0,
        "key_camelot": "8A",
        "key_name": "Am",
        "bpm_confidence": 0.9,
        "bpm_octave": 1,
        "key_confidence": 0.8,
        "key_margin": 0.2,
    }
    with patch("sc_digger.analysis.analyze_track", return_value=fake_analysis), \
         patch("sc_digger.dj_export.read_tags", return_value=("A", "T", 300.0)):
        entries = dj_export.analyze_folder(tmp_path)
    assert len(entries) == 1
    assert entries[0].reliable_bpm is True
    assert entries[0].reliable_key is True


def test_run_audit_handles_none_bitrate_and_structure_error(tmp_path: Path, capsys):
    p = tmp_path / "fake.mp3"
    p.write_bytes(b"123")
    res = audit.AuditResult(
        path=p,
        status=QualityStatus.FAKE_TRANSCODE,
        reason="Fake",
        format="mp3",
        bitrate_kbps=None,
        cutoff_hz=15000,
    )
    summary = audit.AuditSummary(scanned=1, fakes=1, results=[res])
    cfg = _web_cfg(tmp_path)
    col_dir = tmp_path / "collection"
    col_dir.mkdir(exist_ok=True)
    with patch("sc_digger.audit.audit_collection", return_value=summary):
        out = audit.run_audit(cfg, path=col_dir, report_path=tmp_path / "r.html", no_telegram=True)
    assert out.fakes == 1
    assert "?k" in capsys.readouterr().out

    with TrackDB(cfg["state"]["track_db_path"]) as db, \
         patch("sc_digger.audit.check_file", return_value={"quality_status": QualityStatus.OK, "ext": "mp3", "reason": "ok"}), \
         patch("sc_digger.audit.analyze_track", return_value={"bpm": 150.0, "key_camelot": "8A", "key_name": "Am"}), \
         patch("sc_digger.audit.find_first_kick", side_effect=RuntimeError("bad audio")):
        r = audit.audit_file(p, cfg, db, force=True, analyze_structure=True)
    assert r.path == p and r.bpm == 150.0


def test_bot_set_reply_unknown_and_preview_chat_id(tmp_path: Path):
    from sc_digger.mixesdb import Setlist, SetlistCheck, SetlistEntry

    setlist = Setlist(
        page="Test",
        entries=(SetlistEntry(position_s=None, artist="", title=""),),
    )
    match = SetlistCheck(setlist=setlist, owned=(None,))
    bot.SET_STATE["chat1"] = ["Test"]
    with patch("sc_digger.mixesdb.fetch_setlist", return_value=setlist), \
         patch("sc_digger.mixesdb.collection_names", return_value=[]), \
         patch("sc_digger.mixesdb.check_setlist", return_value=match):
        reply = bot.set_reply(_web_cfg(tmp_path), "/set 1", chat_id="chat1")
    assert "liegen in der Sammlung" not in reply
    assert "1 Stelle ist im Wiki nicht benannt." in reply

    with patch("sc_digger.bot.preview_stream_reply", return_value=None) as mock_stream:
        bot.preview_reply(_web_cfg(tmp_path), "/preview sc:12345", chat_id="999")
    mock_stream.assert_called_once()
    assert mock_stream.call_args.kwargs.get("chat_id") == "999"


def test_db_profile_filter_and_offset_without_limit(tmp_path: Path):
    db_path = tmp_path / "tracks.sqlite"
    with TrackDB(db_path, profile_id="p1") as db1:
        db1.db.execute(
            "INSERT INTO exploration_tag_stats (profile_id, tag, uses, successes, last_success_at) "
            "VALUES ('p1', 'schranz', 5, 3, '2099-01-01 00:00:00'), "
            "('p2', 'acid', 5, 3, '2099-01-01 00:00:00')"
        )
        db1.db.execute(
            "INSERT INTO tracks (profile_id, path, mtime, size, artist, title, status) "
            "VALUES ('p1', '/tmp/1.mp3', 1.0, 100, 'A', 'T1', 'inbox'), "
            "('p1', '/tmp/2.mp3', 1.0, 100, 'A', 'T2', 'inbox')"
        )
        db1.db.commit()
        tags = db1.top_exploration_tags()
        assert [t["tag"] for t in tags] == ["schranz"]
        listed = db1.list_tracks(limit=None, offset=1)
        assert [t.title for t in listed] == ["T2"]


def test_build_digest_persists_store_from_download_link(tmp_path: Path):
    cfg = _web_cfg(tmp_path)
    t = _make_track(
        id=42,
        title="Store Track",
        url="https://soundcloud.com/a/store",
        download_kind=DownloadKind.STORE,
        download_link="https://artist.bandcamp.com/track/store",
        purchase_url=None,
    )
    output.build_digest_messages([t], cfg=cfg)
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        row = db.db.execute("SELECT purchase_url FROM store_items WHERE sc_id = 42").fetchone()
    assert row is not None
    assert row[0] == "https://artist.bandcamp.com/track/store"


def test_quality_empty_array_and_pipeline_naive_date():
    assert quality._window_cutoff_hz(np.array([], dtype=np.float32)) == 0.0
    naive_now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    t = _make_track(created_at=naive_now)
    cfg = Config({"scoring": {"min_score": 0, "top_n": 10, "weights": {"recency": 1.0}}, "search": {"max_age_days": 10}})
    pipeline.score_tracks([t], cfg, apply_filter=False)
    assert t.score > 0.0
