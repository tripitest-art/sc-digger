"""Tests für PR 2: Redaction, Telegram-/SoundCloud-Retries, isolierte Downloads, Health-WAL."""
from __future__ import annotations

import io
import logging
import subprocess
from pathlib import Path

import pytest
import requests

from sc_digger import output as out
from sc_digger import redact as redact_mod
from sc_digger import soundcloud as sc_mod
from sc_digger.health import Health
from sc_digger.models import Config
from tests.test_modes import mk

@pytest.fixture
def base_cfg() -> Config:
    return Config({
        "fingerprint": {"check_downloads": False},
        "loudness": {"normalize_inbox": False},
    })


# ------------------------------------------------------------------ Redaction & Web-Logging
def test_redact_masks_web_password_and_wake_url(monkeypatch):
    monkeypatch.setenv("SC_DIGGER_WEB_PASSWORD", "Sup3rSecretPass!")
    monkeypatch.setenv("SC_DIGGER_WAKE_URL", "https://wake.internal.lan/secret-key-99")
    msg = (
        "Web login failed with Sup3rSecretPass! and wake proxy "
        "https://wake.internal.lan/secret-key-99 timed out"
    )
    cleaned = redact_mod.redact(msg)
    assert "Sup3rSecretPass!" not in cleaned
    assert "wake.internal.lan" not in cleaned
    assert "***" in cleaned


def test_redacting_filter_masks_records_even_on_third_party_handler(monkeypatch):
    monkeypatch.setenv("SC_DIGGER_WEB_PASSWORD", "MyWebSecret999")
    records: list[str] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    logger = logging.getLogger("sc_digger.test_filter")
    logger.setLevel(logging.INFO)
    handler = CaptureHandler()
    handler.addFilter(redact_mod.RedactingFilter())
    logger.addHandler(handler)
    try:
        logger.info("Passwort war %s", "MyWebSecret999")
    finally:
        logger.removeHandler(handler)

    assert len(records) == 1
    assert "MyWebSecret999" not in records[0]
    assert "***" in records[0]


def test_redacting_filter_fails_closed_on_redact_error(monkeypatch):
    monkeypatch.setattr(redact_mod, "redact", lambda _: (_ for _ in ()).throw(RuntimeError("boom")))
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "secret %s", ("TOKEN123",), None)
    assert redact_mod.RedactingFilter().filter(record) is True
    assert record.getMessage() == "***"


def test_web_main_installs_redacting_logging(monkeypatch):
    from sc_digger.web import __main__ as web_main

    installed = []
    monkeypatch.setattr(web_main, "install_redacting_logging", lambda lvl: installed.append(lvl))
    monkeypatch.delenv("SC_DIGGER_WEB_PASSWORD", raising=False)

    rc = web_main.main([])
    assert rc == 2
    assert installed == [logging.INFO]


# ------------------------------------------------------------------ telegram_call retries
class _FakeResp:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self) -> dict:
        return self._body


def test_telegram_call_retries_on_429_respecting_retry_after(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(out.time, "sleep", lambda s: sleeps.append(s))
    responses = iter([
        _FakeResp(429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 3}}),
        _FakeResp(200, {"ok": True, "result": {"message_id": 42}}),
    ])
    monkeypatch.setattr(out.requests, "post", lambda url, **kw: next(responses))

    res = out.telegram_call("123456:ABCDEFGHIJKLMNOPQRSTUV", "sendMessage", json={"text": "hi"})
    assert res["result"]["message_id"] == 42
    assert sleeps == [3.0]


def test_telegram_call_retries_on_502_and_rewinds_file_handle(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(out.time, "sleep", lambda s: sleeps.append(s))
    seen_payloads: list[bytes] = []

    def fake_post(url, **kw):
        fh = kw["files"]["voice"][1]
        seen_payloads.append(fh.read())
        if len(seen_payloads) == 1:
            return _FakeResp(502, {"ok": False, "description": "Bad Gateway"})
        return _FakeResp(200, {"ok": True, "result": {"message_id": 7}})

    monkeypatch.setattr(out.requests, "post", fake_post)
    buf = io.BytesIO(b"OggS-audio-data")
    res = out.telegram_call(
        "123456:ABCDEFGHIJKLMNOPQRSTUV",
        "sendVoice",
        files={"voice": ("a.ogg", buf, "audio/ogg")},
    )
    assert res["result"]["message_id"] == 7
    assert seen_payloads == [b"OggS-audio-data", b"OggS-audio-data"]
    assert len(sleeps) == 1


def test_telegram_call_does_not_retry_on_400(monkeypatch):
    calls = []
    monkeypatch.setattr(out.time, "sleep", lambda s: (_ for _ in ()).throw(AssertionError("Kein Sleep bei 400")))

    def fake_post(url, **kw):
        calls.append(1)
        return _FakeResp(400, {"ok": False, "description": "Bad Request"})

    monkeypatch.setattr(out.requests, "post", fake_post)
    with pytest.raises(out.TelegramError, match="Bad Request"):
        out.telegram_call("123456:ABCDEFGHIJKLMNOPQRSTUV", "sendMessage", json={})
    assert len(calls) == 1


def test_rewind_files_logs_warning_when_seek_fails(caplog):
    class _Unseekable:
        def seek(self, pos: int) -> None:
            raise OSError("not seekable")

    with caplog.at_level(logging.WARNING, logger="sc_digger.output"):
        out._rewind_files({"files": {"voice": ("a.ogg", _Unseekable(), "audio/ogg")}})
    assert any("zurückgesetzt" in r.message and "OSError" in r.message for r in caplog.records)


# ------------------------------------------------------------------ download_native isolation
def test_download_native_uses_isolated_temp_dir_and_cleans_up(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    seen_paths: list[Path] = []

    def fake_run(cmd, **kw):
        dl_dir = Path(cmd[cmd.index("--path") + 1])
        seen_paths.append(dl_dir)
        assert dl_dir != inbox and dl_dir.parent == inbox and dl_dir.name.startswith("_dl_scdl_")
        (dl_dir / "[42] Artist - Track.wav").write_bytes(b"RIFFdata")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(out.subprocess, "run", fake_run)
    t = mk(42, downloadable=True)
    res = out.download_native(t, inbox, "tok-secret-123")
    assert res == inbox / "[42] Artist - Track.wav"
    assert res.read_bytes() == b"RIFFdata"
    assert not seen_paths[0].exists()


def test_download_native_handles_missing_scdl_binary_without_raising(tmp_path, monkeypatch, caplog):
    def missing(cmd, **kw):
        raise FileNotFoundError("No such file or directory: 'scdl'")

    monkeypatch.setattr(out.subprocess, "run", missing)
    t = mk(99, downloadable=True)
    with caplog.at_level(logging.WARNING, logger="sc_digger.output"):
        res = out.download_native(t, tmp_path / "inbox", "2-SECRET-9999999")
    assert res is None
    assert "2-SECRET-9999999" not in caplog.text
    assert any("FileNotFoundError" in n for n in t.notes)
    # Kein Temp-Ordner bleibt zurück
    assert list((tmp_path / "inbox").iterdir()) == []


# ------------------------------------------------------------------ finalize_quality error logging + probe reuse
def test_finalize_quality_logs_exception_and_marks_problem(tmp_path, monkeypatch, caplog, base_cfg):
    f = tmp_path / "kaputt.wav"
    f.write_bytes(b"kaputt")
    monkeypatch.setattr(out, "check_file", lambda p, cfg: (_ for _ in ()).throw(RuntimeError("ffprobe boom")))
    t = mk(1)
    with caplog.at_level(logging.WARNING, logger="sc_digger.output"):
        res = out.finalize_quality(t, f, tmp_path, base_cfg)
    assert res is None
    assert "Qualitätsprüfung" in t.problems
    assert any("ffprobe boom" in r.message for r in caplog.records)


def test_finalize_quality_skips_second_ffprobe_when_report_has_is_32bit_flag(tmp_path, monkeypatch, base_cfg):
    f = tmp_path / "ok24.wav"
    f.write_bytes(b"x")
    monkeypatch.setattr(
        out,
        "check_file",
        lambda p, cfg: {"ok": True, "clipped": False, "is_32bit_or_float": False},
    )
    monkeypatch.setattr(
        out,
        "is_32bit_or_float",
        lambda p: (_ for _ in ()).throw(AssertionError("Darf keinen zweiten ffprobe-Aufruf starten")),
    )
    assert out.finalize_quality(mk(1), f, tmp_path, base_cfg) == f


def test_finalize_quality_skips_normalization_when_pcm24_conversion_fails(tmp_path, monkeypatch, base_cfg):
    f = tmp_path / "float32.wav"
    f.write_bytes(b"x")
    monkeypatch.setattr(
        out,
        "check_file",
        lambda p, cfg: {"ok": True, "clipped": False, "is_32bit_or_float": True},
    )
    monkeypatch.setattr(out, "convert_to_pcm24", lambda p: False)
    monkeypatch.setattr(
        out,
        "normalize_inbox_file",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Darf bei fehlgeschlagener Konvertierung nicht normalisieren")),
    )
    t = mk(1)
    assert out.finalize_quality(t, f, tmp_path, base_cfg) == f
    assert "24-Bit-Konvertierung" in t.problems


# ------------------------------------------------------------------ Health WAL + busy_timeout
def test_health_uses_wal_and_busy_timeout(tmp_path):
    with Health(tmp_path / "health.sqlite") as h:
        mode = h.db.execute("PRAGMA journal_mode;").fetchone()[0]
        busy = h.db.execute("PRAGMA busy_timeout;").fetchone()[0]
    assert str(mode).lower() == "wal"
    assert int(busy) >= 30000


# ------------------------------------------------------------------ SoundCloud 5xx retry
def test_soundcloud_get_retries_on_503(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(sc_mod.time, "sleep", lambda s: sleeps.append(s))

    class _Resp:
        def __init__(self, code: int):
            self.status_code = code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

        def json(self):
            return {"ok": True}

    calls = 0

    class _Sess:
        headers: dict = {}

        def get(self, url, **kw):
            nonlocal calls
            calls += 1
            return _Resp(503 if calls == 1 else 200)

    c = sc_mod.SoundCloudClient(request_delay=0)
    c.client_id = "x" * 32
    c.s = _Sess()

    assert c._get("/tracks/1") == {"ok": True}
    assert calls == 2
    assert [s for s in sleeps if s > 0] == [2]
