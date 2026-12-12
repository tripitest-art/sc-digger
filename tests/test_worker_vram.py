"""Tests für Issue #810: VRAM-Prüfung, llama-swap-Unload und pending-Rückgabe ohne echte GPU."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from sc_digger.db import JobType, TrackDB, TrackRecord
from sc_digger.models import Config
from sc_digger.web.app import create_app
from sc_digger.worker import (
    GIB,
    ensure_vram_for_job,
    read_free_vram_bytes,
    run_worker_loop,
    unload_llama_swap,
)

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "geheim-vram-810"
AUTH = ("sc-digger", PASSWORD)


def _write_vram(vram_dir: Path, *, total_gib: float, used_gib: float) -> Path:
    vram_dir.mkdir(parents=True, exist_ok=True)
    (vram_dir / "mem_info_vram_total").write_text(str(int(total_gib * GIB)), encoding="utf-8")
    (vram_dir / "mem_info_vram_used").write_text(str(int(used_gib * GIB)), encoding="utf-8")
    return vram_dir


class _FakeSession:
    def __init__(self, *, get_status: int = 200, post_status: int = 200, on_unload=None):
        self.get_status = get_status
        self.post_status = post_status
        self.on_unload = on_unload
        self.calls: list[tuple[str, str]] = []

    def get(self, url: str, timeout: float = 10.0):
        self.calls.append(("GET", url))
        if 200 <= self.get_status < 300 and self.on_unload:
            self.on_unload()
        return SimpleNamespace(status_code=self.get_status)

    def post(self, url: str, timeout: float = 10.0):
        self.calls.append(("POST", url))
        if 200 <= self.post_status < 300 and self.on_unload:
            self.on_unload()
        return SimpleNamespace(status_code=self.post_status)


def test_read_free_vram_bytes_liest_sysfs_und_toleriert_fehlende_dateien(tmp_path: Path):
    assert read_free_vram_bytes(tmp_path / "missing") is None

    vdir = _write_vram(tmp_path / "drm", total_gib=16.0, used_gib=10.0)
    assert read_free_vram_bytes(vdir) == int(6.0 * GIB)


def test_unload_llama_swap_nutzt_get_und_fallback_post():
    s_get = _FakeSession(get_status=200)
    assert unload_llama_swap("http://127.0.0.1:8080/", session=s_get) is True
    assert s_get.calls == [("GET", "http://127.0.0.1:8080/unload")]

    s_post = _FakeSession(get_status=405, post_status=200)
    assert unload_llama_swap("http://127.0.0.1:8080", session=s_post) is True
    assert s_post.calls == [
        ("GET", "http://127.0.0.1:8080/unload"),
        ("POST", "http://127.0.0.1:8080/api/models/unload"),
    ]


def test_ensure_vram_entlaedt_llama_swap_und_gibt_frei(tmp_path: Path):
    vdir = _write_vram(tmp_path / "drm", total_gib=16.0, used_gib=15.0)
    slept: list[float] = []

    def free_vram():
        _write_vram(vdir, total_gib=16.0, used_gib=2.0)

    sess = _FakeSession(get_status=200, on_unload=free_vram)
    ok, reason = ensure_vram_for_job(
        min_vram_gib=4.0,
        vram_dir=vdir,
        llama_swap_url="http://127.0.0.1:8080",
        unload_wait_s=10.0,
        sleep_fn=slept.append,
        session=sess,
    )
    assert ok is True
    assert reason is None
    assert slept == [10.0]
    assert sess.calls == [("GET", "http://127.0.0.1:8080/unload")]


def test_ensure_vram_bleibt_voll_liefert_false_mit_hinweis(tmp_path: Path):
    vdir = _write_vram(tmp_path / "drm", total_gib=16.0, used_gib=15.5)
    sess = _FakeSession(get_status=200)  # Unload ändert VRAM nicht (Karte bleibt voll)

    ok, reason = ensure_vram_for_job(
        min_vram_gib=4.0,
        vram_dir=vdir,
        llama_swap_url="http://127.0.0.1:8080",
        unload_wait_s=0.0,
        sleep_fn=lambda _: None,
        session=sess,
    )
    assert ok is False
    assert reason is not None
    assert "VRAM" in reason


def test_worker_loop_stellt_job_bei_vollem_vram_auf_pending_statt_failed(tmp_path: Path):
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        t = db.upsert_track(TrackRecord(path="/inbox/614.wav", mtime=1.0, size=100))
        job = db.enqueue_job(t.id, JobType.CUES)
        job_id = int(job.id)

    client_http = TestClient(create_app(cfg, password=PASSWORD))

    class _AdapterClient:
        def claim_job(self, job_type=None):
            r = client_http.post("/api/jobs/claim", json={"job_type": job_type} if job_type else {}, auth=AUTH)
            return r.json().get("job")

        def heartbeat(self, jid):
            return client_http.post(f"/api/jobs/{jid}/heartbeat", auth=AUTH).status_code == 200

        def release_job(self, jid, *, error=None):
            r = client_http.post(f"/api/jobs/{jid}/release", json={"error": error}, auth=AUTH)
            return r.status_code == 200

        def complete_job(self, jid, status, result=None, error=None):
            raise AssertionError("complete_job darf bei vollem VRAM nicht gerufen werden")

    vdir = _write_vram(tmp_path / "drm", total_gib=16.0, used_gib=15.8)
    handler_called = False

    def fake_handler(payload):
        nonlocal handler_called
        handler_called = True
        return {}

    handled = run_worker_loop(
        _AdapterClient(),
        job_type="cues",
        poll_interval=0.0,
        max_jobs=1,
        handler_map={"cues": fake_handler},
        vram_guard=lambda _job: ensure_vram_for_job(
            min_vram_gib=4.0,
            vram_dir=vdir,
            llama_swap_url=None,
        ),
    )

    assert handled == 0
    assert handler_called is False
    # Job steht wieder auf pending (nicht failed!) mit Hinweis in error.
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        after = db.get_job_by_id(job_id)
        assert after is not None
        assert after.status == "pending"
        assert after.error is not None and "VRAM" in after.error


def test_worker_main_uebergibt_vram_guard_nicht_an_alt_attrappen_oder_ohne_sysfs(
    tmp_path: Path, monkeypatch
):
    """Regressionstest: ein DRM-Ordner ohne mem_info_vram_total oder eine fake_loop ohne
    vram_guard darf keinen TypeError auslösen (test_issue_395 auf GitHub-Runnern)."""
    from sc_digger import worker as worker_mod

    empty_drm = tmp_path / "drm_ohne_vram"
    empty_drm.mkdir()
    called: list[dict] = []

    def fake_loop(client, job_type=None, poll_interval=5.0, max_jobs=None, handler_map=None, stop_event=None):
        called.append({"job_type": job_type})
        return 0

    monkeypatch.setattr(worker_mod, "run_worker_loop", fake_loop)
    rc = worker_mod.main([
        "--api-url", "http://127.0.0.1:9999",
        "--password", "test-pw",
        "--embedder", "none",
        "--cue-engine", "local",
        "--vram-dir", str(empty_drm),
        "--once",
    ])
    assert rc == 0
    assert called == [{"job_type": "cues"}]

