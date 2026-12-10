"""Umfassende Workflow-Tests für Slice 2: Idempotenz, FLAC-Streaming, MP3-Global-Gain & DB-Persistierung."""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
import yaml

from sc_digger import loudness, organize, quality, schema
from sc_digger.db import TrackDB
from sc_digger.models import Config
from tests.acceptance.test_issue_74 import make_flac16
from tests.test_loudness import _factor, _signal
from tests.test_modes import mk

ROOT = Path(__file__).resolve().parents[1]
SR = 44100


def _cfg(tmp_path: Path, **loudness_overrides: object) -> Config:
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    raw["fingerprint"] = {"check_downloads": False}
    raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    raw["loudness"] = {**raw.get("loudness", {}), **loudness_overrides}
    return Config(raw)


def _flac_blocks(data: bytes) -> list[tuple[int, bytes]]:
    assert data[:4] == b"fLaC"
    res, pos, last = [], 4, False
    while not last:
        hdr = data[pos]
        last, btype = bool(hdr & 0x80), hdr & 0x7F
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        res.append((btype, data[pos + 4 : pos + 4 + size]))
        pos += 4 + size
    return res


def _make_mp3(path: Path, *, channels: int = 2, amp: float = 0.3, bitrate: str = "320k") -> None:
    from mutagen.id3 import COMM, ID3, TIT2, TPE1

    wav = path.with_suffix(".src.wav")
    t = np.arange(int(SR * 3.0)) / SR
    mono = amp * (0.6 * np.sin(2 * np.pi * 440 * t) + 0.4 * np.sin(2 * np.pi * 1000 * t))
    sig = mono if channels == 1 else np.stack([mono, mono * 0.9], axis=1)
    sf.write(str(wav), sig, SR, subtype="PCM_16", format="WAV")
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-i", str(wav),
            "-c:a", "libmp3lame", "-b:a", bitrate, str(path),
        ],
        check=True,
    )
    wav.unlink()

    tags = ID3()
    tags.add(TIT2(encoding=3, text=["Test MP3"]))
    tags.add(TPE1(encoding=3, text=["Test Artist"]))
    tags.add(COMM(encoding=3, lang="deu", desc="sc-digger", text=["Score: 95p"]))
    tags.save(str(path), v2_version=3)


# ---------------- 1. Idempotenz & Marker-Tags ----------------
def test_idempotency_skips_second_pass_and_reruns_on_target_change(tmp_path):
    from tests.acceptance.test_issue_74 import make_flac16 as make_tagged_flac16

    f = tmp_path / "track.flac"
    make_tagged_flac16(f, _signal(seconds=1.0, amp=0.5))
    cfg = _cfg(tmp_path, normalize_inbox=True, target_lufs=-8.5, max_true_peak_dbfs=-0.5, skip_if_marked=True)

    rep1 = {"ok": True, "integrated_lufs": -5.5, "true_peak_dbfs": 0.5, "loudness_range_lu": 5.0}
    res1 = loudness.normalize_inbox_file_result(f, rep1, cfg)
    assert res1.status == "applied"
    assert res1.gain_db == pytest.approx(-3.0)
    assert rep1["norm_target_lufs"] == -8.5
    assert rep1["norm_max_true_peak_dbfs"] == -0.5

    assert organize.write_tags(f, artist="A", title="T", bpm=155.0, loudness=rep1) is True
    marker = loudness.read_normalization_marker(f)
    assert marker is not None
    assert marker["target_lufs"] == pytest.approx(-8.5)
    assert marker["max_true_peak_dbfs"] == pytest.approx(-0.5)
    assert marker["gain_db"] == pytest.approx(-3.0)

    after_first = f.read_bytes()

    # Zweiter Lauf mit gleichem Zielpegel: komplett übersprungen, byte-identisch, report unverändert
    rep2 = {"ok": True, "integrated_lufs": -8.5, "true_peak_dbfs": -2.5, "loudness_range_lu": 5.0}
    rep2_snapshot = dict(rep2)
    res2 = loudness.normalize_inbox_file_result(f, rep2, cfg)
    assert res2.status == "already_normalized"
    assert res2.gain_db == 0.0
    assert rep2 == rep2_snapshot
    assert loudness.normalize_inbox_file(f, rep2, cfg) == 0.0
    assert f.read_bytes() == after_first

    # Geändertes target_lufs: wird erneut normalisiert
    cfg_new = _cfg(tmp_path, normalize_inbox=True, target_lufs=-10.0, max_true_peak_dbfs=-0.5, skip_if_marked=True)
    rep3 = {"ok": True, "integrated_lufs": -8.5, "true_peak_dbfs": -2.5, "loudness_range_lu": 5.0}
    res3 = loudness.normalize_inbox_file_result(f, rep3, cfg_new)
    assert res3.status == "applied"
    assert res3.gain_db == pytest.approx(-1.5)
    assert f.read_bytes() != after_first


def test_loudness_tag_values_backward_compatible_without_gain_applied():
    rep = {"integrated_lufs": -8.5, "true_peak_dbfs": -1.0, "loudness_range_lu": 5.2}
    tags = organize.loudness_tag_values(rep)
    assert set(tags.keys()) == {
        "REPLAYGAIN_TRACK_GAIN",
        "REPLAYGAIN_TRACK_PEAK",
        "SCDIGGER_LUFS",
        "SCDIGGER_LRA",
    }


# ---------------- 2. Konfigurierbare Toleranz ----------------
def test_configurable_tolerance_lu(tmp_path):
    f = tmp_path / "tol.flac"
    make_flac16(f, _signal(seconds=0.5, amp=0.5))
    before = f.read_bytes()

    # -8.1 vs -8.5 => -0.4 dB: bei tolerance_lu=0.5 übersprungen
    cfg_wide = _cfg(tmp_path, normalize_inbox=True, target_lufs=-8.5, tolerance_lu=0.5)
    rep_skip = {"ok": True, "integrated_lufs": -8.1, "true_peak_dbfs": -1.0, "loudness_range_lu": 4.0}
    rep_skip_orig = dict(rep_skip)
    res_skip = loudness.normalize_inbox_file_result(f, rep_skip, cfg_wide)
    assert res_skip.status == "within_tolerance"
    assert res_skip.gain_db == 0.0
    assert rep_skip == rep_skip_orig
    assert f.read_bytes() == before

    # Bei tolerance_lu=0.1 wird -0.4 dB angewendet
    cfg_tight = _cfg(tmp_path, normalize_inbox=True, target_lufs=-8.5, tolerance_lu=0.1)
    rep_apply = {"ok": True, "integrated_lufs": -8.1, "true_peak_dbfs": -1.0, "loudness_range_lu": 4.0}
    res_apply = loudness.normalize_inbox_file_result(f, rep_apply, cfg_tight)
    assert res_apply.status == "applied"
    assert res_apply.gain_db == pytest.approx(-0.4)
    assert f.read_bytes() != before


# ---------------- 3. FLAC-Block-Streaming (16-Bit & 24-Bit) ----------------
@pytest.mark.parametrize("subtype, bits", [("PCM_16", 16), ("PCM_24", 24)])
def test_flac_block_streaming_forbids_sf_read_and_preserves_metadata(tmp_path, monkeypatch, subtype, bits):
    from mutagen.flac import FLAC, Picture

    f = tmp_path / f"stream_{bits}.flac"
    sig = _signal(seconds=0.6, amp=0.5)
    sf.write(str(f), sig, SR, subtype=subtype, format="FLAC")
    mf = FLAC(str(f))
    mf["TITLE"] = f"Stream {bits}"
    mf["SERATO_MARKERS_V2"] = "YXBwbGljYXRpb24vb2N0ZXQtc3RyZWFt"
    pic = Picture()
    pic.type, pic.mime, pic.data = 3, "image/png", b"\x89PNG-stream"
    mf.add_picture(pic)
    mf.save()

    dtype = "int16" if bits == 16 else "int32"
    old_raw, _ = sf.read(str(f), dtype=dtype)
    old_samples = old_raw if bits == 16 else (old_raw >> 8)
    before_blocks = _flac_blocks(f.read_bytes())

    monkeypatch.setattr(loudness, "_GAIN_CHUNK_FRAMES", 512)
    monkeypatch.setattr(
        sf,
        "read",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("sf.read darf beim FLAC-Streaming nicht aufgerufen werden")),
    )

    assert loudness.apply_gain(f, -4.0) is True

    after_blocks = _flac_blocks(f.read_bytes())
    assert after_blocks[0][0] == 0
    keep = lambda blocks: [(t, b) for t, b in blocks if t not in (0, 3)]
    assert keep(after_blocks) == keep(before_blocks)

    with sf.SoundFile(str(f), "r") as check_sf:
        new_raw = check_sf.read(dtype=dtype)
    new_samples = new_raw if bits == 16 else (new_raw >> 8)
    assert new_samples.shape == old_samples.shape
    assert np.max(np.abs(new_samples.astype(np.int64) - np.round(old_samples * _factor(-4.0)))) <= 2


# ---------------- 4. MP3-Global-Gain-Scaling ----------------
@pytest.mark.parametrize("channels", [2, 1])
def test_mp3_global_gain_scales_lufs_and_preserves_id3(tmp_path, channels):
    from mutagen.id3 import ID3

    p = tmp_path / f"ch{channels}.mp3"
    _make_mp3(p, channels=channels, amp=0.35)

    # apply_gain auf MP3 bleibt False und berührt Datei nicht
    before = p.read_bytes()
    assert loudness.apply_gain(p, -3.0) is False
    assert p.read_bytes() == before

    lufs_0 = quality.loudness_report(p)["integrated_lufs"]
    assert lufs_0 is not None

    # Absenken um ~-4.5 dB (3 * 1.50515 = 4.52 dB)
    ok_down, db_down = loudness.apply_mp3_global_gain(p, -4.5)
    assert ok_down is True
    assert db_down == pytest.approx(-4.52, abs=0.02)
    lufs_down = quality.loudness_report(p)["integrated_lufs"]
    assert lufs_down is not None
    assert (lufs_down - lufs_0) == pytest.approx(db_down, abs=0.4)

    # Anheben um ~+3.0 dB (2 * 1.50515 = 3.01 dB)
    ok_up, db_up = loudness.apply_mp3_global_gain(p, 3.0)
    assert ok_up is True
    assert db_up == pytest.approx(3.01, abs=0.02)
    lufs_up = quality.loudness_report(p)["integrated_lufs"]
    assert lufs_up is not None
    assert (lufs_up - lufs_down) == pytest.approx(db_up, abs=0.4)

    # ID3-Tags bleiben erhalten
    tags = ID3(str(p))
    assert str(tags["TIT2"]) == "Test MP3"
    assert str(tags["TPE1"]) == "Test Artist"
    assert "Score: 95p" in str(tags.get("COMM:sc-digger:deu"))


def test_mp3_broken_untouched_and_opt_in_behavior(tmp_path):
    broken = tmp_path / "broken.mp3"
    broken_bytes = b"\xff\xfb\x90\x00" + bytes(2000)
    broken.write_bytes(broken_bytes)
    assert loudness.apply_mp3_global_gain(broken, -3.0) == (False, 0.0)
    assert broken.read_bytes() == broken_bytes
    assert sorted(p.name for p in tmp_path.iterdir()) == ["broken.mp3"]

    # Opt-in false vs true in normalize_inbox_file_result
    mp3 = tmp_path / "optin.mp3"
    _make_mp3(mp3, channels=2, amp=0.35)
    before = mp3.read_bytes()

    cfg_off = _cfg(tmp_path, normalize_inbox=True, mp3_global_gain=False)
    rep_off = {"ok": True, "integrated_lufs": -5.5, "true_peak_dbfs": 0.0, "loudness_range_lu": 4.0}
    rep_off_orig = dict(rep_off)
    res_off = loudness.normalize_inbox_file_result(mp3, rep_off, cfg_off)
    assert res_off.status == "unsupported_format"
    assert res_off.gain_db == 0.0
    assert rep_off == rep_off_orig
    assert mp3.read_bytes() == before

    cfg_on = _cfg(tmp_path, normalize_inbox=True, mp3_global_gain=True)
    rep_on = {"ok": True, "integrated_lufs": -5.5, "true_peak_dbfs": 0.0, "loudness_range_lu": 4.0}
    res_on = loudness.normalize_inbox_file_result(mp3, rep_on, cfg_on)
    assert res_on.status == "applied"
    assert res_on.gain_db == pytest.approx(-3.01, abs=0.02)
    assert rep_on["gain_applied_db"] == pytest.approx(-3.01, abs=0.02)
    assert rep_on["integrated_lufs"] == pytest.approx(-8.51, abs=0.05)


def test_mp3_global_gain_preserves_short_blocks_and_stream_integrity(tmp_path):
    """Transientes Material mit window_switching_flag=1 (Short Blocks) bleibt fehlerfrei und exakt skaliert."""
    from sc_digger.quality import verify_audio_integrity

    sr = 44100
    raw = tmp_path / "transients.f32"
    sig = np.zeros((sr * 4, 2), dtype=np.float32)
    for i in range(0, sr * 4, sr // 4):
        sig[i : i + 64] = 0.8
    raw.write_bytes(sig.tobytes())

    mp3 = tmp_path / "transients.mp3"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(raw),
            "-c:a", "libmp3lame", "-b:a", "320k", str(mp3),
        ],
        check=True,
    )

    # Nachweis, dass die MP3 tatsächlich Short-Block-Granules (window_switching_flag=1) enthält
    data = mp3.read_bytes()
    with open(mp3, "rb") as fh:
        pos = loudness._parse_id3v2_end(fh, len(data))
    ws1 = 0
    first = True
    while pos + 4 <= len(data):
        if data[pos : pos + 3] == b"TAG":
            break
        has_crc, fsize, ssize, ngr, nch, shdr, cbits = loudness._parse_mp3_frame_header(data[pos : pos + 4])
        side_start = pos + 4 + (2 if has_crc else 0)
        if not first:
            sb = data[side_start : side_start + ssize]
            for gr in range(ngr):
                for ch in range(nch):
                    if loudness._read_bits(sb, shdr + (gr * nch + ch) * cbits + 33, 1):
                        ws1 += 1
        first = False
        pos += fsize
    assert ws1 > 0, "Testsignal muss Short Blocks (window_switching_flag=1) auslösen"

    before = quality.loudness_report(mp3)["integrated_lufs"]
    assert before is not None
    ok, applied = loudness.apply_mp3_global_gain(mp3, -4.5)
    assert ok is True
    assert applied == pytest.approx(-4.52, abs=0.02)

    after = quality.loudness_report(mp3)["integrated_lufs"]
    assert after is not None
    assert abs((after - before) - applied) <= 0.4
    intact, detail = verify_audio_integrity(mp3)
    assert intact is True, detail


def test_mp3_global_gain_mpeg2_22khz_and_stream_integrity(tmp_path):
    """MPEG-2 Layer III (22,05 kHz, ch_info_bits=63) skaliert fehlerfrei."""
    from sc_digger.quality import verify_audio_integrity

    mp3 = tmp_path / "mpeg2.mp3"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=22050:duration=4",
            "-ac", "2", "-ar", "22050", "-c:a", "libmp3lame", "-b:a", "128k",
            str(mp3),
        ],
        check=True,
    )
    before = quality.loudness_report(mp3)["integrated_lufs"]
    assert before is not None
    ok, applied = loudness.apply_mp3_global_gain(mp3, -3.0)
    assert ok is True
    assert applied == pytest.approx(-3.01, abs=0.02)

    after = quality.loudness_report(mp3)["integrated_lufs"]
    assert after is not None
    assert abs((after - before) - applied) <= 0.4
    intact, detail = verify_audio_integrity(mp3)
    assert intact is True, detail


# ---------------- 5. DB-Persistierung in finish_file() ----------------
def test_finish_file_persists_loudness_in_trackdb(tmp_path, monkeypatch):
    from sc_digger import main as m
    import sc_digger.output as out

    inbox = tmp_path / "inbox"
    inbox.mkdir(parents=True)
    f = inbox / "[12345] Artist - Track.flac"
    make_flac16(f, _signal(seconds=0.5, amp=0.4))

    cfg = _cfg(tmp_path, normalize_inbox=False)
    cfg.raw["download"] = {**cfg.raw.get("download", {}), "inbox_dir": str(inbox), "collection_dir": str(tmp_path / "coll")}
    cfg.raw["organize"] = {**cfg.raw.get("organize", {}), "enabled": False, "write_tags": False, "detect_bpm": False, "detect_key": False}
    cfg.raw["cues"] = {"auto_queue": False}
    cfg.raw["embeddings"] = {"auto_queue": False}

    monkeypatch.setattr(
        out,
        "check_file",
        lambda p, c: {
            "ok": True,
            "ext": "flac",
            "integrated_lufs": -8.4,
            "true_peak_dbfs": -0.6,
            "loudness_range_lu": 5.7,
        },
    )

    t = mk(12345)
    t.url = "https://soundcloud.com/a/t"
    res = m.finish_file(t, f, inbox, cfg)
    assert res == f

    with TrackDB(cfg.raw["state"]["track_db_path"]) as db:
        row = db.get_track_by_path(str(f))
        assert row is not None
        assert row.lufs == pytest.approx(-8.4)
        assert row.true_peak_dbfs == pytest.approx(-0.6)
        assert row.loudness_range_lu == pytest.approx(5.7)


# ---------------- 6. Schema-Validierung für config.yaml ----------------
def test_config_yaml_validates_with_new_loudness_fields():
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    problems = schema.validate_config(raw)
    assert [p for p in problems if p.level == "error"] == []
    assert raw["loudness"]["tolerance_lu"] == 0.2
    assert raw["loudness"]["skip_if_marked"] is True
    assert raw["loudness"]["mp3_global_gain"] is False
