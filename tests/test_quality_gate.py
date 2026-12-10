"""Tests für das gehärtete Qualitäts-Gate und die fehlerresistente Quarantäne."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import sc_digger.output as out
import sc_digger.quality as quality
from sc_digger.models import Config, Track
from sc_digger.quality import check_file, spectral_cutoff_hz, verify_audio_integrity
from sc_digger.schema import validate_config
from sc_digger.web.intake import _rejected_path
from tests.test_modes import mk
from tests.helpers.audio_fixtures import (
    make_corrupt_file,
    make_hf_spike_fake_wav,
    make_schranz_wav,
    make_transcode_mp3,
    make_vbr_mp3,
    make_white_noise,
)

ROOT = Path(__file__).resolve().parent.parent
CFG = Config.load(ROOT / "config.yaml")


def _cfg_with_paths(tmp_path: Path, **quality_overrides) -> Config:
    raw = {**CFG.raw}
    raw["quality"] = {**CFG["quality"], **quality_overrides}
    inbox = tmp_path / "inbox"
    raw["download"] = {
        **CFG["download"],
        "inbox_dir": str(inbox),
        "intake_dir": str(inbox / "_eingang"),
        "collection_dir": str(tmp_path / "coll"),
    }
    raw["state"] = {
        **CFG["state"],
        "db_path": str(tmp_path / "state.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    raw["fingerprint"] = {"check_downloads": False}
    raw["loudness"] = {**CFG["loudness"], "normalize_inbox": False}
    return Config(raw)


def _track(name: str = "Artist - Track") -> Track:
    return mk(1, title=name, artist="Artist")


def test_real_lossless_320_and_v0_pass_quality_gate(tmp_path):
    wav = make_schranz_wav(tmp_path / "schranz.wav", bits=24)
    mp3_320 = make_white_noise(
        tmp_path / "real320.mp3",
        codec="libmp3lame",
        extra_args=("-b:a", "320k"),
    )
    v0 = make_vbr_mp3(tmp_path / "v0.mp3", quality=0)

    r_wav = check_file(wav, CFG)
    assert r_wav["ok"] is True
    assert r_wav["cutoff_hz"] >= 19500
    assert r_wav["is_vbr"] is False

    r_320 = check_file(mp3_320, CFG)
    assert r_320["ok"] is True
    assert r_320["cutoff_hz"] >= 19000
    assert r_320["is_vbr"] is False

    r_v0 = check_file(v0, CFG)
    assert r_v0["ok"] is True
    assert r_v0["cutoff_hz"] >= 19000
    assert r_v0["is_vbr"] is True


def test_fake_320_transcode_is_rejected(tmp_path):
    fake = make_transcode_mp3(tmp_path / "fake320.mp3", src_kbps=128, dst_kbps=320)
    r = check_file(fake, CFG)
    assert r["ok"] is False
    assert r["cutoff_hz"] < 19000
    assert "Spektrum endet bei" in r["reason"]


def test_hf_spike_fake_wav_is_not_fooled_by_single_bin_spike(tmp_path):
    # Schmalbandiges HF-Artefakt (~-50 dB unter Referenz): 1–2 Bins breit im Hanning-Fenster
    spike_wav = make_hf_spike_fake_wav(tmp_path / "spike_fake.wav", spike_amp=0.0004)
    # Mit altem Verhalten (1 Bin) hätte der 20,5-kHz-Spike das Gate ausgetrickst
    assert spectral_cutoff_hz(spike_wav, min_consecutive_bins=1) >= 20000
    # Mit min_consecutive_bins=4 landet das Cutoff zuverlässig unter 17 kHz
    assert spectral_cutoff_hz(spike_wav, min_consecutive_bins=4) < 17000

    r = check_file(spike_wav, CFG)
    assert r["ok"] is False
    assert r["cutoff_hz"] < 17000
    assert "Spektrum endet bei" in r["reason"]


def test_vbr_outliers_spectrum_vs_bitrate_floor(tmp_path, monkeypatch):
    # V7 mit niedrigem Cutoff muss am Spektrum scheitern (test_issue_39-Vertrag)
    v7 = make_vbr_mp3(tmp_path / "v7.mp3", quality=7)
    r_v7 = check_file(v7, CFG)
    assert r_v7["ok"] is False
    assert r_v7["is_vbr"] is True
    assert r_v7["reason"].startswith("VBR-MP3, aber Spektrum endet bei")

    # VBR-Ausreißer mit hohem Cutoff, aber zu niedriger Durchschnittsbitrate
    v0 = make_vbr_mp3(tmp_path / "v0_low_br.mp3", quality=0)
    monkeypatch.setattr(
        quality,
        "probe",
        lambda _p: {
            "streams": [{"codec_name": "mp3", "sample_rate": "44100", "bit_rate": "112000"}],
            "format": {"format_name": "mp3", "duration": "8.0", "bit_rate": "112000"},
        },
    )
    monkeypatch.setattr(quality, "spectral_cutoff_hz", lambda *a, **kw: 20000.0)
    r_floor = check_file(v0, CFG)
    assert r_floor["ok"] is False
    assert r_floor["is_vbr"] is True
    assert r_floor["reason"] == "VBR-MP3 mit nur 112 kbps (Minimum 140 kbps)"


def test_low_sample_rate_is_rejected(tmp_path):
    low_sr = make_white_noise(tmp_path / "low_sr.wav", sr=22050, codec="pcm_s16le")
    r = check_file(low_sr, CFG)
    assert r["ok"] is False
    assert r["sample_rate"] == 22050
    assert r["reason"] == "Samplerate zu niedrig (22050 Hz, Minimum 44100 Hz)"


def test_corrupt_truncated_mp3_flagged_and_quarantined(tmp_path):
    cfg = _cfg_with_paths(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    inbox.mkdir(parents=True, exist_ok=True)
    corrupt = make_corrupt_file(inbox / "broken.mp3", mode="truncated_mp3")

    r = check_file(corrupt, cfg)
    assert r["ok"] is False
    assert r["corrupt"] is True
    assert r["reason"].startswith("Beschädigte Audiodatei (")

    t = _track("broken")
    res = out.finalize_quality(t, corrupt, inbox, cfg)
    assert res is None
    assert not corrupt.exists()
    assert (inbox / "_rejected" / "corrupt" / "broken.mp3").exists()


def test_verify_audio_integrity_handles_errors_without_raising(tmp_path, monkeypatch):
    bad_wav = make_corrupt_file(tmp_path / "bad.wav", mode="bad_header_wav")
    ok, msg = verify_audio_integrity(bad_wav)
    assert ok is False
    assert msg

    zero = make_corrupt_file(tmp_path / "zero.mp3", mode="zero_bytes")
    ok_z, msg_z = verify_audio_integrity(zero)
    assert ok_z is False
    assert msg_z

    def raise_missing(*_a, **_kw):
        raise FileNotFoundError("ffmpeg missing")

    monkeypatch.setattr(quality, "_run", raise_missing)
    ok_m, msg_m = verify_audio_integrity(bad_wav)
    assert ok_m is False
    assert "ffmpeg missing" in msg_m

    def raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=1)

    monkeypatch.setattr(quality, "_run", raise_timeout)
    ok_t, _msg_t = verify_audio_integrity(bad_wav, timeout=1)
    assert ok_t is False


def test_check_file_exception_quarantines_inbox_but_leaves_intake(tmp_path, monkeypatch):
    cfg = _cfg_with_paths(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    intake = Path(cfg["download"]["intake_dir"])
    inbox.mkdir(parents=True, exist_ok=True)
    intake.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(out, "check_file", lambda _p, _cfg: (_ for _ in ()).throw(RuntimeError("ffprobe kaputt")))

    direct_file = inbox / "direct.wav"
    direct_file.write_bytes(b"broken")
    t1 = _track("direct")
    assert out.finalize_quality(t1, direct_file, inbox, cfg) is None
    assert not direct_file.exists()
    assert (inbox / "_rejected" / "corrupt" / "direct.wav").exists()

    intake_file = intake / "manual.wav"
    intake_file.write_bytes(b"broken")
    t2 = _track("manual")
    assert out.finalize_quality(t2, intake_file, inbox, cfg) is None
    assert intake_file.exists()
    assert not (inbox / "_rejected" / "corrupt" / "manual.wav").exists()


def test_quarantine_move_is_collision_safe(tmp_path, monkeypatch):
    cfg = _cfg_with_paths(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    inbox.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(out, "check_file", lambda p, _cfg: {
        "file": p.name, "codec": "mp3", "ext": "mp3", "bitrate_kbps": 128,
        "sample_rate": 44100, "cutoff_hz": 16000, "ok": False, "reason": "Fake",
    })

    f1 = inbox / "dup_name.mp3"
    f1.write_bytes(b"first")
    out.finalize_quality(_track("first"), f1, inbox, cfg)

    f2 = inbox / "dup_name.mp3"
    f2.write_bytes(b"second")
    out.finalize_quality(_track("second"), f2, inbox, cfg)

    first_q = inbox / "_rejected" / "dup_name.mp3"
    second_q = inbox / "_rejected" / "dup_name_1.mp3"
    assert first_q.read_bytes() == b"first"
    assert second_q.read_bytes() == b"second"


def test_web_intake_rejected_path_finds_unmeasurable_and_corrupt(tmp_path):
    inbox = tmp_path / "inbox"
    for sub, name in [("unmeasurable", "silent.wav"), ("corrupt", "broken.mp3")]:
        d = inbox / "_rejected" / sub
        d.mkdir(parents=True, exist_ok=True)
        target = d / name
        target.write_bytes(b"x")
        assert _rejected_path(inbox, name) == str(target)


def test_schema_validates_updated_config():
    errors = validate_config(CFG.raw)
    assert errors == []
