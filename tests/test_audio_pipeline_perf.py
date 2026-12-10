"""Tests für PR 1: Audio-Performance, Streaming-Normalisierung und Subprozess-Prüfung."""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from sc_digger import cues, loudness, quality, rekordbox, structure
from sc_digger.models import Config
from tests.test_loudness import (
    _chunks,
    _factor,
    _from24_be,
    _from24_le,
    _signal,
    make_aiff24,
    make_wav_extensible,
)
from tests.test_rekordbox import _create_audio

ROOT = Path(__file__).resolve().parents[1]
CFG = Config.load(ROOT / "config.yaml")


# ------------------------------------------------------------------ loudness streaming
def test_loudness_wav_streaming_over_multiple_chunks_preserves_chunks_and_samples(tmp_path, monkeypatch):
    """WAV-Normalisierung arbeitet in kleinen Blöcken statt die ganze Datei in den RAM zu laden."""
    f = tmp_path / "chunked.wav"
    sig = _signal(seconds=0.5, amp=0.5)
    make_wav_extensible(f, sig, bits=24)
    before = f.read_bytes()

    # Sehr kleine Chunk-Größe erzwingt viele Blöcke (~43 Chunks bei 0,5 s @ 44,1 kHz).
    monkeypatch.setattr(loudness, "_GAIN_CHUNK_FRAMES", 512)

    orig_read_bytes = Path.read_bytes

    def _forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError(f"apply_gain darf nicht read_bytes() aufrufen: {self}")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    assert loudness.apply_gain(f, -4.0) is True
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)

    after = f.read_bytes()
    assert len(after) == len(before)
    cb, ca = _chunks(before), _chunks(after)
    assert [c for c, _ in ca] == [c for c, _ in cb]
    for (cid, pb), (_, pa) in zip(cb, ca):
        if cid == b"data":
            assert len(pa) == len(pb)
        else:
            assert pa == pb, cid
    old = _from24_le(dict(cb)[b"data"])
    new = _from24_le(dict(ca)[b"data"])
    assert np.max(np.abs(new - np.round(old * _factor(-4.0)))) <= 2


def test_loudness_aiff_streaming_over_multiple_chunks(tmp_path, monkeypatch):
    f = tmp_path / "chunked.aiff"
    sig = _signal(seconds=0.5, amp=0.4)
    make_aiff24(f, sig)
    before = f.read_bytes()

    monkeypatch.setattr(loudness, "_GAIN_CHUNK_FRAMES", 512)
    assert loudness.apply_gain(f, 3.0) is True

    after = f.read_bytes()
    assert len(after) == len(before)
    cb, ca = _chunks(before, big=True), _chunks(after, big=True)
    assert [c for c, _ in ca] == [c for c, _ in cb]
    for (cid, pb), (_, pa) in zip(cb, ca):
        if cid == b"SSND":
            assert pa[:8] == pb[:8] and len(pa) == len(pb)
        else:
            assert pa == pb, cid
    old = _from24_be(dict(cb)[b"SSND"][8:])
    new = _from24_be(dict(ca)[b"SSND"][8:])
    assert np.max(np.abs(new - np.round(old * _factor(3.0)))) <= 2


# ------------------------------------------------------------------ quality: probe + exit codes
def test_is_32bit_or_float_reuses_probe_info_without_extra_ffprobe(tmp_path, monkeypatch):
    f32 = tmp_path / "f32.wav"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "anoisesrc=c=white:a=0.3:s=1:d=2", "-c:a", "pcm_f32le", str(f32),
    ], check=True)
    info = quality.probe(f32)
    assert "sample_fmt" in info["streams"][0]

    called = []
    monkeypatch.setattr(quality, "_run", lambda *a, **kw: called.append(a))

    assert quality.is_32bit_or_float(f32, probe_info=info) is True
    assert called == []


def test_check_file_reports_is_32bit_or_float_flag(tmp_path):
    f32 = tmp_path / "f32.wav"
    s24 = tmp_path / "s24.wav"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "anoisesrc=c=white:a=0.3:s=1:d=5", "-c:a", "pcm_f32le", str(f32),
    ], check=True)
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
        "anoisesrc=c=white:a=0.3:s=1:d=5", "-c:a", "pcm_s24le", str(s24),
    ], check=True)
    assert quality.check_file(f32, CFG)["is_32bit_or_float"] is True
    assert quality.check_file(s24, CFG)["is_32bit_or_float"] is False


def test_decode_window_logs_warning_and_returns_empty_on_ffmpeg_error(tmp_path, monkeypatch, caplog):
    p = tmp_path / "broken.wav"
    p.write_bytes(b"broken")
    fake = SimpleNamespace(returncode=1, stdout=b"\x00" * 1024, stderr=b"Invalid data found")
    monkeypatch.setattr(quality, "_run", lambda *a, **kw: fake)

    with caplog.at_level(logging.WARNING, logger="sc_digger.quality"):
        arr = quality._decode_window(p, 5, 0)

    assert arr.size == 0
    assert any("Exit-Code 1" in r.message and "Invalid data found" in r.message for r in caplog.records)


def test_loudness_report_returns_none_and_logs_on_ffmpeg_error(tmp_path, monkeypatch, caplog):
    p = tmp_path / "broken.wav"
    p.write_bytes(b"broken")
    fake = SimpleNamespace(
        returncode=1,
        stdout=b"",
        stderr=b"I: -7.0 LUFS\nPeak: 0.0 dBFS\nLRA: 5.0 LU\nDecoder crash",
    )
    monkeypatch.setattr(quality, "_run", lambda *a, **kw: fake)

    with caplog.at_level(logging.WARNING, logger="sc_digger.quality"):
        rep = quality.loudness_report(p)

    assert rep == {
        "integrated_lufs": None,
        "true_peak_dbfs": None,
        "loudness_range_lu": None,
    }
    assert any("Exit-Code 1" in r.message and "Decoder crash" in r.message for r in caplog.records)


# ------------------------------------------------------------------ cues batch + rekordbox 1x open
@pytest.mark.parametrize("ext", [".mp3", ".flac", ".wav"])
def test_write_cue_tags_writes_all_tags_in_single_pass(tmp_path, ext):
    p = _create_audio(tmp_path / f"track{ext}", artist="A", title="T", bpm=155.0)
    ok = cues.write_cue_tags(
        p,
        first_kick_s=4.25,
        drop_s=32.5,
        drop2_s=96.0,
        breakdown_s=24.0,
        breakdown_kind="groove",
    )
    assert ok is True
    raw = cues.read_string_tags(
        p,
        (cues.FIRST_KICK_TAG, cues.DROP_TAG, cues.DROP2_TAG, cues.BREAKDOWN_TAG, cues.BREAKDOWN_KIND_TAG),
    )
    assert raw[cues.FIRST_KICK_TAG] == "4.250"
    assert raw[cues.DROP_TAG] == "32.500"
    assert raw[cues.DROP2_TAG] == "96.000"
    assert raw[cues.BREAKDOWN_TAG] == "24.000"
    assert raw[cues.BREAKDOWN_KIND_TAG] == "groove"


def test_write_cue_tags_skips_invalid_value_and_still_writes_valid_ones(tmp_path):
    p = _create_audio(tmp_path / "partial.mp3")
    ok = cues.write_cue_tags(p, first_kick_s=5.0, drop_s=-3.0)
    assert ok is False
    assert cues.read_first_kick_tag(p) == pytest.approx(5.0, abs=0.001)
    assert cues.read_drop_tag(p) is None


def test_rekordbox_scan_inbox_opens_each_file_only_once(tmp_path, monkeypatch):
    import mutagen

    inbox = tmp_path / "inbox"
    p_mp3 = _create_audio(
        inbox / "150-155" / "5A" / "one.mp3",
        artist="Artist 1",
        title="Track 1",
        bpm=152.0,
        key_camelot="5A",
        loudness={"integrated_lufs": -8.2},
    )
    p_flac = _create_audio(
        inbox / "155-160" / "8A" / "two.flac",
        artist="Artist 2",
        title="Track 2",
        bpm=158.0,
        key_camelot="8A",
        loudness={"integrated_lufs": -7.5},
    )
    assert cues.write_cue_tags(
        p_mp3, first_kick_s=1.5, drop_s=30.0, drop2_s=90.0, breakdown_s=20.0, breakdown_kind="silence",
    )
    assert cues.write_cue_tags(
        p_flac, first_kick_s=2.0, drop_s=45.0, breakdown_s=32.0, breakdown_kind="groove",
    )

    opens = []
    orig_file = mutagen.File

    def _counting_file(*args, **kwargs):
        opens.append(args[0])
        return orig_file(*args, **kwargs)

    monkeypatch.setattr(mutagen, "File", _counting_file)
    monkeypatch.setattr(
        cues,
        "read_string_tags",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Darf Dateien nicht erneut öffnen")),
    )

    tracks = rekordbox.scan_inbox(inbox)
    assert len(tracks) == 2
    assert len(opens) == 2  # Genau 1× pro Datei statt 7×

    by_name = {t.path.name: t for t in tracks}
    assert by_name["one.mp3"].first_kick_s == pytest.approx(1.5, abs=0.001)
    assert by_name["one.mp3"].drop_s == pytest.approx(30.0, abs=0.001)
    assert by_name["one.mp3"].drop2_s == pytest.approx(90.0, abs=0.001)
    assert by_name["one.mp3"].breakdown_s == pytest.approx(20.0, abs=0.001)
    assert by_name["one.mp3"].breakdown_kind == "silence"
    assert by_name["one.mp3"].lufs == pytest.approx(-8.2, abs=0.1)

    assert by_name["two.flac"].first_kick_s == pytest.approx(2.0, abs=0.001)
    assert by_name["two.flac"].drop_s == pytest.approx(45.0, abs=0.001)
    assert by_name["two.flac"].breakdown_s == pytest.approx(32.0, abs=0.001)
    assert by_name["two.flac"].breakdown_kind == "groove"
    assert by_name["two.flac"].lufs == pytest.approx(-7.5, abs=0.1)


# ------------------------------------------------------------------ structure single-decode
def test_analyze_track_structure_decodes_only_once(tmp_path, monkeypatch):
    from tests.test_structure import _make_wav

    p = _make_wav(tmp_path / "kick.wav", seconds=12.0, with_kick=True)
    calls = []
    orig_detect = structure._detect_kick_runs

    def _counting_detect(path: Path):
        calls.append(path)
        return orig_detect(path)

    monkeypatch.setattr(structure, "_detect_kick_runs", _counting_detect)

    fk, segs = structure.analyze_track_structure(p)
    assert len(calls) == 1
    assert fk == pytest.approx(0.0, abs=0.05)
    assert len(segs) == 1 and segs[0].kind == "main"


def test_structure_decode_audio_logs_stderr_on_error(tmp_path, monkeypatch, caplog):
    p = tmp_path / "bad.wav"
    p.write_bytes(b"bad")
    fake = SimpleNamespace(returncode=1, stdout=b"", stderr=b"moov atom not found")
    monkeypatch.setattr(structure.subprocess, "run", lambda *a, **kw: fake)

    with caplog.at_level(logging.WARNING, logger="sc_digger.structure"):
        assert structure._decode_audio(p) is None

    assert any("Exit-Code 1" in r.message and "moov atom not found" in r.message for r in caplog.records)
