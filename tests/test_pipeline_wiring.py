"""Tests für PR 3: Pipeline-Wiring, State-Idempotenz, Locking und DB-Batching."""
from __future__ import annotations

import io
from pathlib import Path

import pytest

from sc_digger import bot as bot_mod
from sc_digger import main as m
from sc_digger import output as out
from sc_digger.collection import open_collection
from sc_digger.db import JobType, TrackDB, TrackRecord, TrackStatus, enqueue_cue_job
from sc_digger.fingerprint import Fingerprint, encode_fingerprint
from sc_digger.models import Config, DownloadKind
from sc_digger.runlock import run_lock
from sc_digger.structure import Segment
from sc_digger.web.intake import process_uploaded_audio
from tests.test_modes import mk


def _minimal_cfg(tmp_path: Path, **extra) -> Config:
    raw = {
        "search": {
            "tags": ["schranz"],
            "bpm_min": 150,
            "bpm_max": 165,
            "bpm_unknown_policy": "keep",
            "max_age_days": 14,
            "limit_per_tag": 10,
            "followed_users": [],
            "reference_accounts": [],
        },
        "scoring": {
            "min_plays": 0,
            "min_like_ratio": 0.0,
            "min_percentile": 0,
            "weights": {"like_ratio": 1.0},
            "artist_reputation": {"enabled": False},
        },
        "download": {
            "collection_dir": str(tmp_path / "coll"),
            "inbox_dir": str(tmp_path / "inbox"),
            "intake_dir": str(tmp_path / "inbox" / "_eingang"),
            "auto_download_native_only": True,
        },
        "organize": {
            "enabled": True,
            "bpm_bucket_size": 5,
            "default_genre": "Schranz",
            "detect_bpm": False,
            "detect_key": False,
            "write_tags": True,
        },
        "fingerprint": {"check_downloads": True},
        "loudness": {"normalize_inbox": False},
        "cues": {"auto_queue": True},
        "embeddings": {"auto_queue": False},
        "state": {
            "db_path": str(tmp_path / "seen.sqlite"),
            "track_db_path": str(tmp_path / "tracks.sqlite"),
        },
        "telegram": {"max_items_per_digest": 25, "feedback_buttons": True},
        "rekordbox": {"xml_enabled": False, "cues_phrase_align": True},
        "health": {"alert_after_bad_runs": 2},
        "digest": {"sunday_summary": False},
        "web": {"public_url": "https://dash.example"},
    }
    raw.update(extra)
    return Config(raw)


# ------------------------------------------------------------------ deliver: cfg + dry_run no DB write
def test_deliver_passes_cfg_for_detail_urls_and_skips_db_writes_in_dry_run(tmp_path, monkeypatch):
    cfg = _minimal_cfg(tmp_path)
    t = mk(123, purchase_url="https://artist.bandcamp.com/track/demo")
    t.download_kind = DownloadKind.STORE
    t.download_link = t.purchase_url

    # 1) Dry-Run: darf store_items nicht in tracks.sqlite anlegen/schreiben
    m.deliver("Test", [t], [], cfg, dry_run=True, no_telegram=True)
    assert not Path(cfg["state"]["track_db_path"]).exists()

    # 2) Echter Lauf (no_telegram=False, send_digest/document abgefangen):
    #    store_items wird geschrieben UND Dashboard-Detail-URL aus cfg["web"]["public_url"] genutzt.
    sent_msgs: list[out.DigestMessage] = []
    monkeypatch.setattr(m, "send_digest", lambda c, msgs, **kw: sent_msgs.extend(msgs))
    monkeypatch.setattr(m, "send_telegram_document", lambda *a, **kw: None)

    m.deliver("Test", [t], [], cfg, dry_run=False, no_telegram=False)
    assert sent_msgs and "https://dash.example/track/sc/123" in sent_msgs[0].text
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        items = db.get_store_items()
    assert [it["sc_id"] for it in items] == [123]


# ------------------------------------------------------------------ finish_file: single-decode, batch cues, problems, fingerprint
def test_finish_file_uses_single_structure_decode_and_batch_cue_write(tmp_path, monkeypatch):
    cfg = _minimal_cfg(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    inbox.mkdir(parents=True)
    f = inbox / "[55] Artist - Track.wav"
    f.write_bytes(b"RIFF")

    t = mk(55)
    t.bpm = 155.0
    t.fingerprint = encode_fingerprint([10, 20, 30])
    t.fingerprint_duration = 180.5

    monkeypatch.setattr(m, "finalize_quality", lambda trk, p, inb, c: (setattr(trk, "quality_report", {"ok": True, "ext": "wav"}) or p))
    monkeypatch.setattr(m, "write_tags", lambda *a, **kw: True)
    monkeypatch.setattr(m, "organize", lambda p, inb, **kw: p)

    struct_calls = []
    cue_calls = []
    segs = [Segment("intro", 0.0, 4.0), Segment("main", 4.0, 20.0), Segment("breakdown", 20.0, 30.0), Segment("main", 30.0, 60.0)]
    monkeypatch.setattr(m, "analyze_track_structure", lambda p: (struct_calls.append(p) or (4.0, segs)))
    monkeypatch.setattr(m, "write_cue_tags", lambda p, **kw: (cue_calls.append(kw) or True))

    out_path = m.finish_file(t, f, inbox, cfg)
    assert out_path == f
    assert len(struct_calls) == 1
    assert len(cue_calls) == 1
    assert cue_calls[0]["first_kick_s"] == 4.0
    assert cue_calls[0]["drop_s"] is not None
    assert cue_calls[0]["breakdown_s"] is not None

    with TrackDB(cfg["state"]["track_db_path"]) as db:
        rec = db.get_track_by_path(f)
        assert rec is not None
        assert rec.fingerprint == t.fingerprint
        assert rec.fingerprint_duration == pytest.approx(180.5)


def test_finish_file_marks_tagging_problem_when_write_tags_returns_false(tmp_path, monkeypatch):
    cfg = _minimal_cfg(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    inbox.mkdir(parents=True)
    f = inbox / "t.wav"
    f.write_bytes(b"x")
    t = mk(1)

    monkeypatch.setattr(m, "finalize_quality", lambda trk, p, inb, c: (setattr(trk, "quality_report", {"ok": True}) or p))
    monkeypatch.setattr(m, "write_tags", lambda *a, **kw: False)
    monkeypatch.setattr(m, "analyze_track_structure", lambda p: (None, []))
    monkeypatch.setattr(m, "organize", lambda p, inb, **kw: p)

    m.finish_file(t, f, inbox, cfg)
    assert "Tagging" in t.problems


def test_record_nachbearbeitung_counts_tracks_with_problems_even_without_quality_report(tmp_path):
    cfg = _minimal_cfg(tmp_path)
    t = mk(1)
    t.quality_report = None
    t.problems.append("Qualitätsprüfung")

    m.record_nachbearbeitung(cfg, [t], no_telegram=True)

    import sqlite3
    with sqlite3.connect(cfg["state"]["db_path"]) as conn:
        rows = conn.execute("SELECT mode, ok, found, error FROM runs").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == "nachbearbeitung"
    assert rows[0][1] == 0
    assert "Qualitätsprüfung 1" in rows[0][3]


def test_reject_if_duplicate_attaches_fingerprint_on_track(tmp_path, monkeypatch):
    cfg = _minimal_cfg(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    inbox.mkdir(parents=True)
    f = inbox / "t.wav"
    f.write_bytes(b"x")
    fp = Fingerprint(values=[1, 2, 3, 4], duration=210.0)
    monkeypatch.setattr(out, "compute_fingerprint", lambda p: fp)
    monkeypatch.setattr(out, "find_same_recording", lambda f_obj, db: None)

    t = mk(7)
    assert out.reject_if_duplicate(t, f, inbox, cfg) == f
    assert t.fingerprint == encode_fingerprint([1, 2, 3, 4])
    assert t.fingerprint_duration == pytest.approx(210.0)


# ------------------------------------------------------------------ incremental seen marking on partial digest failure
def test_discover_marks_already_sent_chunk_even_when_second_chunk_fails(tmp_path, monkeypatch):
    cfg = _minimal_cfg(tmp_path)
    tracks = [mk(i, playback_count=1000, likes_count=100) for i in range(1, 13)]  # 12 Tracks -> 2 Nachrichten (10 + 2)

    class _SC:
        def search_tag(self, tag, age, limit):
            return list(tracks)

        def user_uploads(self, p, age):
            return []

        def reference_activity(self, p, age, limit):
            return []

    monkeypatch.setattr(m, "SoundCloudClient", _SC)
    monkeypatch.setattr(m, "retry_downloads", lambda sc, c: [])
    monkeypatch.setattr(m, "run_intake", lambda c: [])
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCDEFGHIJKLMNOPQRSTUV")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "99999")

    calls = 0

    def fake_tg(token, method, **kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"ok": True, "result": {"message_id": 1}}
        raise out.TelegramError("sendMessage: Telegram 502: Bad Gateway")

    monkeypatch.setattr(out, "telegram_call", fake_tg)

    with pytest.raises(out.TelegramError):
        m._discover(cfg, dry_run=False, no_telegram=False)

    with out.State(cfg["state"]["db_path"]) as st:
        seen_count = st.db.execute("SELECT COUNT(*) FROM seen").fetchone()[0]
    # Erste Nachricht (10 Tracks) wurde zugestellt und direkt gesichert, zweite (2 Tracks) bleibt ungesehen.
    assert seen_count == 10


# ------------------------------------------------------------------ TrackDB: WAL/busy_timeout, idempotent enqueue_cue_job, batch snapshots
def test_trackdb_busy_timeout_and_idempotent_enqueue_cue_job(tmp_path):
    db_path = tmp_path / "tracks.sqlite"
    with TrackDB(db_path) as db:
        assert int(db.db.execute("PRAGMA busy_timeout;").fetchone()[0]) >= 30000
        rec = db.upsert_track(TrackRecord(path="/inbox/a.wav", mtime=1.0, size=10, status=TrackStatus.INBOX))
        j1 = enqueue_cue_job(db, rec)
        j2 = enqueue_cue_job(db, rec)
        assert j1 is not None and j2 is not None
        assert j1.id == j2.id
        count = db.db.execute("SELECT COUNT(*) FROM jobs WHERE track_id = ? AND job_type = ?",
                              (rec.id, JobType.CUES.value)).fetchone()[0]
        assert count == 1


def test_record_track_snapshots_daily_deduplicates_within_same_batch(tmp_path):
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        t1 = mk(10, playback_count=500, likes_count=20)
        t2 = mk(10, playback_count=600, likes_count=25)  # doppelte ID im selben Aufruf
        t3 = mk(11, playback_count=700, likes_count=30)
        stored = db.record_track_snapshots_daily([t1, t2, t3], recorded_at="2026-12-10 08:00:00")
        assert stored == 2
        assert db.record_track_snapshots_daily([t1, t3], recorded_at="2026-12-10 20:00:00") == 0
        assert db.record_track_snapshots_daily([t1], recorded_at="2026-12-11 08:00:00") == 1


# ------------------------------------------------------------------ open_collection: kein geschlossenes DB-Handle
def test_open_collection_clears_closed_db_handle_so_reload_succeeds(tmp_path):
    cfg = _minimal_cfg(tmp_path)
    coll_dir = Path(cfg["download"]["collection_dir"])
    coll_dir.mkdir(parents=True)
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        db.upsert_track(TrackRecord(
            path=str(coll_dir / "Artist - Track.wav"),
            mtime=1.0, size=100, status=TrackStatus.ARCHIVE,
        ))
    coll = open_collection(cfg)
    assert coll.db is None
    assert len(coll.index) == 1
    # Ein späteres reload() darf nicht mit "Cannot operate on a closed database" abbrechen.
    coll.reload()


# ------------------------------------------------------------------ run_lock in bot.py & web/intake.py
def test_web_intake_rejects_cleanly_when_run_lock_is_busy(tmp_path, monkeypatch):
    cfg = _minimal_cfg(tmp_path)
    monkeypatch.setattr("sc_digger.web.intake.run_lock", lambda d, mode, **kw: run_lock(d, mode, wait_s=0.0, poll_s=0.01))
    lock_dir = Path(cfg["state"]["db_path"]).parent
    with run_lock(lock_dir, "discover", wait_s=0.0):
        res = process_uploaded_audio(io.BytesIO(b"RIFFdata"), "track.wav", cfg)
    assert res.ok is False
    assert res.status == "error"
    assert "aktiv" in res.message.lower()
    # Keine zurückgelassene Datei im Eingangsordner
    intake_dir = Path(cfg["download"]["intake_dir"])
    assert list(intake_dir.iterdir()) == []


def test_bot_handle_message_reports_busy_when_run_lock_held(tmp_path, monkeypatch):
    cfg = _minimal_cfg(tmp_path)
    monkeypatch.setattr(bot_mod, "run_lock", lambda d, mode, **kw: run_lock(d, mode, wait_s=0.0, poll_s=0.01))
    sent: list[str] = []
    monkeypatch.setattr(bot_mod, "_send_text", lambda c, cid, txt, **kw: sent.append(txt))
    monkeypatch.setattr(
        bot_mod,
        "run_link",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("run_link darf bei aktiver Sperre nicht laufen")),
    )
    lock_dir = Path(cfg["state"]["db_path"]).parent
    with run_lock(lock_dir, "discover", wait_s=0.0):
        bot_mod.handle_message(cfg, object(), "1", "https://soundcloud.com/a/b")
    assert any("aktiv" in msg.lower() for msg in sent)
