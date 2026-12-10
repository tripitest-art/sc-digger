"""Gezielte Unit- und Integrationstests für Edge Cases bei Schranz/Hard-Techno-Tracks.

Abgedeckte Bereiche:
1. ffprobe-Auswertung & Audio-Qualitätsprüfung (quality, collection.probe_duration, preview)
2. LUFS-Berechnung & Pegel-Normalisierung (quality.loudness_report, loudness, organize)
3. Duplicate-Matching (collection, fingerprint)
4. Export: Cues, Rekordbox-XML, M3U8, Telegram-Digest & Export-TXT

Alle Tests laufen rein lokal (tmp_path, Fakes für Subprozesse/Telegram), ohne Netzwerk.
Die Tests prüfen das erwartete robuste Soll-Verhalten: auf dem ungefixten Stand von main
reproduzieren sie die identifizierten stillen Fehler und Abbrüche unmittelbar.
"""
from __future__ import annotations

import base64
from datetime import datetime
import json
import math
from pathlib import Path
import struct
import subprocess
import unicodedata
import xml.etree.ElementTree as ET

import numpy as np
import pytest
import soundfile as sf

from sc_digger import cues, dj_export, fingerprint, loudness, organize, output, preview, quality, rekordbox
from sc_digger.collection import Collection, NameIndex, name_key, names_match, probe_duration
from sc_digger.db import TrackDB, TrackRecord, TrackStatus
from sc_digger.models import Config, DownloadKind, Track
from sc_digger.web.routes.mix import render_set_xml

CFG = Config.load(Path(__file__).resolve().parent.parent / "config.yaml")


# ------------------------------------------------------------------ Hilfsfunktionen
def _make_wav(path: Path, samples: np.ndarray, sr: int = 44100, subtype: str = "PCM_16") -> Path:
    sf.write(str(path), samples, sr, format="WAV", subtype=subtype)
    return path


def _make_empty_data_wav(path: Path, sr: int = 44100, channels: int = 2, bits: int = 16) -> Path:
    """Synthetische gültige RIFF/WAVE-Datei mit 0 Sample-Bytes im data-Chunk."""
    block_align = channels * (bits // 8)
    byte_rate = sr * block_align
    fmt_payload = struct.pack("<HHIIHH", 1, channels, sr, byte_rate, block_align, bits)
    fmt_chunk = b"fmt " + struct.pack("<I", len(fmt_payload)) + fmt_payload
    data_chunk = b"data" + struct.pack("<I", 0)
    riff_body = b"WAVE" + fmt_chunk + data_chunk
    path.write_bytes(b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body)
    return path


def _make_negative_channels_aiff(path: Path) -> Path:
    """Korrupte FORM/AIFF-Datei mit negativem numChannels (-2) im COMM-Chunk."""
    # COMM: numChannels (signed int16 = -2), numSampleFrames (uint32 = 16), sampleSize (int16 = 16), 10B sr80
    comm_payload = struct.pack(">hIh", -2, 16, 16) + b"\x40\x0e\xac\x44\x00\x00\x00\x00\x00\x00"
    comm_chunk = b"COMM" + struct.pack(">I", len(comm_payload)) + comm_payload
    ssnd_payload = struct.pack(">II", 0, 0) + b"\x00" * 64
    ssnd_chunk = b"SSND" + struct.pack(">I", len(ssnd_payload)) + ssnd_payload
    body = b"AIFF" + comm_chunk + ssnd_chunk
    path.write_bytes(b"FORM" + struct.pack(">I", len(body)) + body)
    return path


def _cp(returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["fake"], returncode=returncode, stdout=stdout, stderr=stderr)


def _mk_track(
    *,
    id: int = 1,
    title: str = "Surrender",
    artist: str = "Ueberrest",
    url: str = "https://soundcloud.com/test/track",
    duration_ms: int | None = 210_000,
    genre: str = "Schranz",
    download_kind: DownloadKind = DownloadKind.NATIVE,
) -> Track:
    t = Track(
        id=id,
        title=title,
        artist=artist,
        artist_url="https://soundcloud.com/test",
        url=url,
        created_at="2026-12-01T12:00:00Z",
        duration_ms=duration_ms if duration_ms is not None else 0,
        genre=genre,
        tags=["schranz"],
        description="",
        bpm=160.0,
        plays=5000,
        likes=200,
        reposts=30,
        comments=5,
        downloadable=True,
        has_downloads_left=True,
        purchase_url=None,
        purchase_title=None,
        download_kind=download_kind,
    )
    if duration_ms is None:
        t.duration_ms = None  # type: ignore[assignment]
    return t


# ==================================================================
# 1. ffprobe-Auswertung & Audio-Qualitätsprüfung
# ==================================================================
class TestFfprobeAndQualityEdgeCases:
    def test_check_file_handles_na_bitrate_and_sample_rate(self, tmp_path, monkeypatch):
        """ffprobe liefert bei FLAC/WAV regelmäßig 'N/A' für stream.bit_rate oder sample_rate."""
        f = tmp_path / "schranz_160bpm.flac"
        f.write_bytes(b"fLaC")

        fake_probe = {
            "streams": [{
                "codec_name": "flac",
                "sample_fmt": "s16",
                "sample_rate": "N/A",
                "channels": 2,
                "bit_rate": "N/A",
                "bits_per_raw_sample": "16",
            }],
            "format": {
                "format_name": "flac",
                "duration": "240.0",
                "bit_rate": "1050000",
            },
        }
        monkeypatch.setattr(quality, "probe", lambda _p: fake_probe)
        monkeypatch.setattr(quality, "spectral_cutoff_hz", lambda *_a, **_kw: 21500.0)
        monkeypatch.setattr(quality, "verify_audio_integrity", lambda _p: (True, ""))
        monkeypatch.setattr(quality, "loudness_report", lambda _p: {
            "integrated_lufs": -5.8, "true_peak_dbfs": 0.4, "loudness_range_lu": 4.2,
        })

        report = quality.check_file(f, CFG)
        assert report["ok"] is True
        # Fallback auf format.bit_rate statt ValueError bei stream.bit_rate == "N/A"
        assert report["bitrate_kbps"] == 1050
        assert report["sample_rate"] == 0

    def test_check_file_handles_null_format_json(self, tmp_path, monkeypatch):
        """Unerwartetes ffprobe-JSON mit format=null darf keinen AttributeError werfen."""
        f = tmp_path / "weird.flac"
        f.write_bytes(b"fLaC")
        fake_probe = {
            "streams": [{"codec_name": "flac", "sample_fmt": "s16", "sample_rate": "44100"}],
            "format": None,
        }
        monkeypatch.setattr(quality, "probe", lambda _p: fake_probe)
        monkeypatch.setattr(quality, "spectral_cutoff_hz", lambda *_a, **_kw: 21000.0)
        monkeypatch.setattr(quality, "verify_audio_integrity", lambda _p: (True, ""))
        monkeypatch.setattr(quality, "loudness_report", lambda _p: {
            "integrated_lufs": -6.0, "true_peak_dbfs": 0.0, "loudness_range_lu": 4.0,
        })

        report = quality.check_file(f, CFG)
        assert report["ok"] is True
        assert report["duration"] is None

    def test_check_file_empty_streams_gives_clear_no_audio_reason(self, tmp_path, monkeypatch):
        """Korrupte/Video-only-Datei mit streams=[] darf nicht fälschlich als Lossy-Stream gelten."""
        f = tmp_path / "empty_stream.wav"
        f.write_bytes(b"RIFF")
        monkeypatch.setattr(quality, "probe", lambda _p: {"streams": [], "format": {"format_name": "wav"}})

        report = quality.check_file(f, CFG)
        assert report["ok"] is False
        assert "Kein Audio-Stream" in report["reason"]

    def test_probe_invalid_or_non_dict_json_raises_runtime_error(self, tmp_path, monkeypatch):
        """Leere oder nicht-Objekt-Ausgabe trotz Exit-Code 0 liefert definierten RuntimeError."""
        f = tmp_path / "corrupt.wav"
        f.write_bytes(b"junk")
        for payload in (b"", b"not json", b"null", b"[]"):
            monkeypatch.setattr(quality, "_run", lambda *_a, _p=payload, **_kw: _cp(0, stdout=_p))
            with pytest.raises(RuntimeError):
                quality.probe(f)

    def test_loudness_report_timeout_does_not_abort_check_file(self, tmp_path, monkeypatch):
        """Ein ebur128-Timeout darf einen bestandenen Track nicht abbrechen lassen (None-Werte)."""
        f = tmp_path / "long_hardtechno_mix.wav"
        f.write_bytes(b"RIFF")
        monkeypatch.setattr(quality, "probe", lambda _p: {
            "streams": [{"codec_name": "pcm_s16le", "sample_fmt": "s16", "sample_rate": "44100"}],
            "format": {"format_name": "wav", "duration": "300.0", "bit_rate": "1411200"},
        })
        monkeypatch.setattr(quality, "spectral_cutoff_hz", lambda *_a, **_kw: 21500.0)

        def _timeout(*_a, **_kw):
            raise subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=180)

        monkeypatch.setattr(quality, "_run", _timeout)

        report = quality.check_file(f, CFG)
        assert report["ok"] is True
        assert report["integrated_lufs"] is None
        assert report["true_peak_dbfs"] is None
        assert report["loudness_range_lu"] is None
        assert report["clipped"] is False

    def test_decode_window_timeout_falls_back_to_next_window(self, tmp_path, monkeypatch):
        """Timeout im ersten Spektrums-Fenster darf spectral_cutoff_hz nicht abbrechen lassen."""
        f = tmp_path / "track.wav"
        f.write_bytes(b"RIFF")
        sr = quality._SR
        rng = np.random.default_rng(42)
        noise = (rng.uniform(-0.3, 0.3, size=sr * 6)).astype(np.float32).tobytes()
        calls = {"n": 0}

        def _fake_run(*_a, **_kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=180)
            return _cp(0, stdout=noise)

        monkeypatch.setattr(quality, "_run", _fake_run)
        cutoff = quality.spectral_cutoff_hz(f, seconds=6, offsets=(60, 120))
        assert cutoff >= 19000.0

    def test_decode_window_and_preview_handle_unaligned_pcm_bytes(self, tmp_path, monkeypatch):
        """Abgeschnittene f32le-Bytefolge (kein Vielfaches von 4) darf keinen ValueError werfen."""
        f = tmp_path / "truncated.wav"
        f.write_bytes(b"RIFF")
        raw = np.zeros(10, dtype=np.float32).tobytes() + b"\x01\x02\x03"  # 43 Bytes

        monkeypatch.setattr(quality, "_run", lambda *_a, **_kw: _cp(0, stdout=raw))
        arr = quality._decode_window(f, seconds=5, offset=0)
        assert arr.dtype == np.float32
        assert arr.size == 10

        monkeypatch.setattr(preview.subprocess, "run", lambda *_a, **_kw: _cp(0, stdout=raw))
        parr = preview._decode_mono(f, 8000)
        assert parr is not None
        assert parr.size == 10

    def test_window_cutoff_hz_short_audio_returns_zero_without_indexerror(self):
        """Audio kürzer als n_fft (4096 Samples) darf keinen IndexError auf Skalar-NaN werfen."""
        short = np.full(1024, 0.5, dtype=np.float32)
        assert quality._window_cutoff_hz(short) == 0.0

    @pytest.mark.parametrize("filename", [
        "Label: Artist - Schranz (160 BPM).wav",
        "-LeadingDash Hardtechno.wav",
    ])
    def test_probe_real_ffprobe_with_colon_or_leading_dash_relative_path(self, tmp_path, monkeypatch, filename):
        """Echtes ffprobe darf relative Pfade mit ':' (Protokoll) oder führendem '-' (Flag) nicht ablehnen."""
        sr = 44100
        t = np.arange(sr) / sr
        sig = (0.2 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
        _make_wav(tmp_path / filename, np.column_stack([sig, sig]), sr=sr)

        monkeypatch.chdir(tmp_path)
        info = quality.probe(Path(filename))
        assert info["streams"][0]["codec_name"] == "pcm_s16le"

    def test_probe_duration_rejects_inf_and_nan(self, tmp_path, monkeypatch):
        """ffprobe-Dauer 'inf' darf in probe_duration nicht als gültige Dauer durchgehen."""
        f = tmp_path / "inf.wav"
        f.write_bytes(b"RIFF")
        for bad in ("inf", "-inf", "NaN"):
            monkeypatch.setattr(
                "sc_digger.collection.quality_probe",
                lambda _p, _v=bad: {"format": {"duration": _v}},
            )
            assert probe_duration(f) is None


# ==================================================================
# 2. LUFS-Berechnung & Pegel-Normalisierung
# ==================================================================
class TestLufsAndNormalizationEdgeCases:
    def test_loudness_report_parses_plus_signed_true_peak(self, tmp_path, monkeypatch):
        """Schranz-Inter-Sample-Peaks mit '+'-Vorzeichen ('Peak: +1.4 dBFS') müssen geparst werden."""
        f = tmp_path / "isp.wav"
        f.write_bytes(b"RIFF")
        stderr = (
            b"  Summary:\n"
            b"    Integrated loudness:\n"
            b"      I:         -5.1 LUFS\n"
            b"    Loudness range:\n"
            b"      LRA:        3.8 LU\n"
            b"    True peak:\n"
            b"      Peak:      +1.4 dBFS\n"
        )
        monkeypatch.setattr(quality, "_run", lambda *_a, **_kw: _cp(0, stderr=stderr))
        res = quality.loudness_report(f)
        assert res["integrated_lufs"] == -5.1
        assert res["loudness_range_lu"] == 3.8
        assert res["true_peak_dbfs"] == 1.4

    def test_loudness_report_ignores_metadata_lines_before_summary(self, tmp_path, monkeypatch):
        """Kommentar-Metadaten vor 'Summary:' dürfen nicht als Messung gewertet werden, wenn Summary -inf zeigt."""
        f = tmp_path / "meta_lufs.wav"
        f.write_bytes(b"RIFF")
        stderr = (
            b"Input #0, wav, from 'meta_lufs.wav':\n"
            b"  Metadata:\n"
            b"    comment         : Track note\n"
            b"      I:         -14.0 LUFS\n"
            b"      Peak:      -1.0 dBFS\n"
            b"  Summary:\n"
            b"    Integrated loudness:\n"
            b"      I:         -inf LUFS\n"
            b"    True peak:\n"
            b"      Peak:      -inf dBFS\n"
        )
        monkeypatch.setattr(quality, "_run", lambda *_a, **_kw: _cp(0, stderr=stderr))
        res = quality.loudness_report(f)
        assert res["integrated_lufs"] is None
        assert res["true_peak_dbfs"] is None

    def test_plan_gain_rejects_nan_and_inf_without_bypassing_headroom(self):
        """NaN im true_peak darf den Headroom-Schutz nicht aushebeln; inf/nan in lufs -> 0.0."""
        assert loudness.plan_gain(-12.0, float("nan"), target_lufs=-8.5, max_true_peak_dbfs=-0.5) == 0.0
        assert loudness.plan_gain(float("nan"), -1.0) == 0.0
        assert loudness.plan_gain(float("inf"), -1.0) == 0.0
        assert loudness.plan_gain(float("-inf"), -5.0) == 0.0
        assert loudness.plan_gain(-12.0, float("inf")) == 0.0

    @pytest.mark.parametrize("bad_gain", [float("nan"), float("inf"), float("-inf")])
    def test_apply_gain_non_finite_gain_leaves_audio_untouched(self, tmp_path, bad_gain):
        """Nicht-finiter Gain darf eine WAV-Datei niemals überschreiben/zerstören."""
        sr = 44100
        sig = np.full((1024, 2), 0.25, dtype=np.float32)
        wav = _make_wav(tmp_path / "safe.wav", sig, sr=sr)
        before = wav.read_bytes()

        assert loudness.apply_gain(wav, bad_gain) is False
        assert wav.read_bytes() == before

    def test_apply_gain_empty_wav_data_chunk_returns_false(self, tmp_path):
        """Eine WAV-Datei mit 0 Sample-Bytes darf nicht als erfolgreich normalisiert gelten."""
        wav = _make_empty_data_wav(tmp_path / "empty.wav")
        assert loudness.apply_gain(wav, -3.0) is False

    def test_inspect_aiff_rejects_negative_channel_count(self, tmp_path):
        """Korrupte AIFF mit negativem numChannels darf keinen negativen block_align liefern."""
        aiff = _make_negative_channels_aiff(tmp_path / "bad_channels.aiff")
        size = aiff.stat().st_size
        with open(aiff, "rb") as fh:
            assert loudness._inspect_aiff(fh, size) is None

    def test_normalize_inbox_file_string_lufs_and_none_config_defaults(self, tmp_path):
        """String-LUFS im Report darf Datei und Report nicht auseinanderlaufen lassen; None nutzt Default."""
        sr = 44100
        t = np.arange(sr) / sr
        sig = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
        wav = _make_wav(tmp_path / "norm.wav", np.column_stack([sig, sig]), sr=sr)
        report = {"integrated_lufs": "-5.5", "true_peak_dbfs": "0.5", "loudness_range_lu": 4.0}
        cfg = Config(raw={"loudness": {
            "normalize_inbox": True,
            "target_lufs": None,
            "max_true_peak_dbfs": None,
        }})

        gain = loudness.normalize_inbox_file(wav, report, cfg)
        assert gain == -3.0
        assert report["gain_applied_db"] == -3.0
        assert report["integrated_lufs"] == -8.5
        assert report["true_peak_dbfs"] == -2.5

    def test_loudness_tag_values_skips_nan_and_preserves_valid_fields(self):
        """NaN/inf darf nie als 'nan dB' getaggt werden; ein kaputtes Feld verwirft nicht alle anderen."""
        assert organize.loudness_tag_values({
            "integrated_lufs": float("nan"),
            "true_peak_dbfs": float("inf"),
            "loudness_range_lu": float("-inf"),
        }) == {}

        partial = organize.loudness_tag_values({
            "integrated_lufs": -6.0,
            "true_peak_dbfs": "N/A",
            "loudness_range_lu": 4.2,
        })
        assert partial["SCDIGGER_LUFS"] == "-6.0"
        assert partial["REPLAYGAIN_TRACK_GAIN"] == "-12.00 dB"
        assert partial["SCDIGGER_LRA"] == "4.2"
        assert "REPLAYGAIN_TRACK_PEAK" not in partial


# ==================================================================
# 3. Duplicate-Matching (Namens-Matcher & Fingerprints)
# ==================================================================
class TestDuplicateMatchingEdgeCases:
    def test_sc_id_prefix_in_collection_filename_does_not_block_duplicate(self, tmp_path):
        """Dateien aus der sc-digger-Inbox ([123456789] Artist - Title.wav) in der Sammlung
        dürfen nicht wegen der ID in eckigen Klammern als fremder Remixer gelten."""
        coll_dir = tmp_path / "collection"
        coll_dir.mkdir()
        (coll_dir / "[123456789] Ueberrest - Surrender.wav").write_bytes(b"RIFF")

        coll = Collection(coll_dir, duration_fn=None)
        incoming = _mk_track(id=999999999, title="Surrender", artist="Ueberrest", url="https://sc/1", duration_ms=210_000)
        assert coll.find_duplicate(incoming) == "[123456789] Ueberrest - Surrender.wav"

    def test_different_dj_remixers_do_not_false_match_on_dj_prefix(self):
        """Zwei verschiedene Remixe mit 'DJ' im Namen dürfen kein False Positive sein."""
        a = name_key("Ueberrest", "Surrender (DJ Alpha Edit)")
        b = name_key("Ueberrest", "Surrender (DJ Beta Edit)")
        assert names_match(a, b) is False

    def test_different_remixers_with_shared_feat_do_not_false_match(self):
        """Gemeinsames '(feat. Lena)' darf verschiedene Edits nicht fälschlich zusammenwerfen."""
        a = name_key("Ueberrest", "Surrender (feat. Lena) (VRTGØ Edit)")
        b = name_key("Ueberrest", "Surrender (feat. Lena) (Klangkuenstler Edit)")
        assert names_match(a, b) is False

    @pytest.mark.parametrize("bpm_tag", ["(160 BPM)", "[158BPM]", "(162 bpm)"])
    def test_bpm_tag_in_parentheses_does_not_block_duplicate(self, bpm_tag):
        """BPM-Zusätze in Klammern auf SoundCloud sind kein Remixer."""
        a = name_key("Ueberrest", f"Surrender {bpm_tag}")
        b = name_key(None, "Ueberrest - Surrender")
        assert names_match(a, b) is True

    def test_nested_parentheses_preserve_remixer_identity(self):
        """Verschachtelte Klammern dürfen den eigentlichen Remixer nicht abschneiden."""
        same_a = name_key("Ueberrest", "Surrender ((Hard) VRTGØ Remix)")
        same_b = name_key("Ueberrest", "Surrender (VRTGO Remix)")
        diff_c = name_key("Ueberrest", "Surrender ((Hard) OtherGuy Remix)")
        assert names_match(same_a, same_b) is True
        assert names_match(same_a, diff_c) is False

    def test_unparenthesized_remix_does_not_match_original(self):
        """'Artist - Track - VRTGO Remix' (ohne Klammern) ist kein Duplikat des Originals."""
        remix = name_key("Ueberrest", "Surrender - VRTGO Remix")
        original = name_key("Ueberrest", "Surrender")
        assert names_match(remix, original) is False

    def test_collection_find_duplicate_handles_none_duration_ms(self, tmp_path):
        """Fehlendes duration_ms (None) darf in find_duplicate keinen TypeError werfen."""
        coll_dir = tmp_path / "collection"
        coll_dir.mkdir()
        (coll_dir / "Ueberrest - Surrender.wav").write_bytes(b"RIFF")

        coll = Collection(coll_dir, duration_fn=lambda _p: 210.0)
        incoming = _mk_track(id=1, title="Surrender", artist="Ueberrest", url="https://sc/1", duration_ms=None)
        assert coll.find_duplicate(incoming) == "Ueberrest - Surrender.wav"

    def test_corrupt_fingerprint_in_db_does_not_crash_duplicate_groups(self):
        """Ein korrupter Base64-Fingerprint (z. B. 5 Bytes) darf duplicate_groups nicht abbrechen."""
        valid_fp = fingerprint.encode_fingerprint([0x12345678] * 80)
        corrupt_b64 = base64.b64encode(b"\x01\x02\x03\x04\x05").decode("ascii")  # 5 Bytes != Vielfaches von 4
        recs = [
            TrackRecord(id=1, path="/m/a.wav", mtime=1.0, size=1, fingerprint=valid_fp, fingerprint_duration=210.0),
            TrackRecord(id=2, path="/m/b.wav", mtime=1.0, size=1, fingerprint=valid_fp, fingerprint_duration=210.5),
            TrackRecord(id=3, path="/m/bad.wav", mtime=1.0, size=1, fingerprint=corrupt_b64, fingerprint_duration=210.2),
        ]
        groups = fingerprint.duplicate_groups(recs)
        assert len(groups) == 1
        assert [r.path for r in groups[0]] == ["/m/a.wav", "/m/b.wav"]

    def test_compute_fingerprint_rejects_nan_duration_and_empty_values(self, tmp_path, monkeypatch):
        """fpcalc mit NaN-Dauer oder leerer Fingerprint-Liste muss None liefern."""
        f = tmp_path / "silent.wav"
        f.write_bytes(b"RIFF")
        for payload in (
            {"duration": "NaN", "fingerprint": [1, 2, 3]},
            {"duration": 210.0, "fingerprint": []},
            {"duration": 0.0, "fingerprint": [1, 2, 3]},
        ):
            monkeypatch.setattr(
                fingerprint.subprocess,
                "run",
                lambda *_a, _p=payload, **_kw: subprocess.CompletedProcess(
                    args=["fpcalc"], returncode=0, stdout=json.dumps(_p), stderr=""
                ),
            )
            assert fingerprint.compute_fingerprint(f) is None


# ==================================================================
# 4. Export: Cues, Rekordbox-XML, M3U8, Digest & Export-TXT
# ==================================================================
class TestExportEdgeCases:
    def test_build_xml_strips_xml10_control_chars_for_valid_roundtrip(self):
        """Illegale XML-1.0-Steuerzeichen (\x00, \x07, \x1b) aus ID3/RIFF-Tags dürfen das XML nicht brechen."""
        track = rekordbox.InboxTrack(
            path=Path("/music/inbox/160-165/5A/[42] Überrest - Höll\x00e (VRTGØ\x07 Edit).wav"),
            title="Höll\x00e (VRTGØ\x07 Edit)",
            artist="Überrest\x1b",
            genre="Schranz\x00",
            bpm=160.0,
            key="5A",
            comment="Score: 99p\x08 | Hard",
            duration_s=210.0,
            size=1024,
            added=datetime(2026, 12, 10, 12, 0),
        )
        xml_str = rekordbox.build_xml([track], {"/music/inbox": "C:/Music/Inbox"})
        # Muss ohne ParseError sowohl mit ET.fromstring als auch parse_rekordbox_xml lesbar sein
        root = ET.fromstring(xml_str)
        node = root.find("COLLECTION/TRACK")
        assert node is not None
        assert "\x00" not in (node.get("Name") or "")
        assert "\x07" not in (node.get("Name") or "")
        parsed = rekordbox.parse_rekordbox_xml(xml_str, {"/music/inbox": "C:/Music/Inbox"})
        assert len(parsed) == 1

    def test_build_xml_handles_nan_duration_and_bpm_without_crash(self):
        """NaN/inf bei duration_s oder bpm darf build_xml (inkl. BPM-Playlists) nicht crashen."""
        track = rekordbox.InboxTrack(
            path=Path("/music/inbox/track.wav"),
            title="Corrupt Meta",
            artist="DJ",
            genre="Schranz",
            bpm=float("nan"),
            key="5A",
            comment="",
            duration_s=float("nan"),
            size=100,
            added=datetime(2026, 12, 10, 12, 0),
            first_kick_s=float("inf"),
        )
        xml_str = rekordbox.build_xml([track], {"/music/inbox": "C:/Music/Inbox"}, bpm_bucket_size=5)
        root = ET.fromstring(xml_str)
        node = root.find("COLLECTION/TRACK")
        assert node is not None
        assert node.get("TotalTime") == "0"
        assert node.get("AverageBpm") is None
        assert node.find("TEMPO") is None

    def test_build_xml_active_loop_never_emits_negative_start(self):
        """Active Loop darf bei kurzem Track / spätem first_kick_s nie negativen Start erzeugen."""
        track = rekordbox.InboxTrack(
            path=Path("/music/inbox/short.wav"),
            title="Short Tool",
            artist="DJ",
            genre="Schranz",
            bpm=150.0,  # beat_s = 0.4s, 16 beats = 6.4s, 4 beats = 1.6s
            key="5A",
            comment="",
            duration_s=6.9,  # > 6.4s -> raw_start = 0.5s
            size=100,
            added=datetime(2026, 12, 10, 12, 0),
            first_kick_s=1.0,  # bar_index = floor((0.5 - 1.0) / 1.6) = -1 -> -0.6s!
        )
        xml_str = rekordbox.build_xml(
            [track], {"/music/inbox": "C:/Music/Inbox"}, active_loop=True, active_loop_beats=16
        )
        root = ET.fromstring(xml_str)
        loops = [m for m in root.findall("COLLECTION/TRACK/POSITION_MARK") if m.get("Type") == "4"]
        for lp in loops:
            assert float(lp.get("Start", "0")) >= 0.0

    def test_parse_rekordbox_xml_accepts_utf8_bom_path_and_string(self, tmp_path):
        """Windows-Rekordbox-Exporte mit UTF-8 BOM dürfen weder als Path noch als str scheitern."""
        xml_body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<DJ_PLAYLISTS Version="1.0.0"><COLLECTION Entries="1">'
            '<TRACK Name="Banger" Artist="DJ" Location="file://localhost/C:/Music/banger.wav" Rating="255"/>'
            '</COLLECTION></DJ_PLAYLISTS>'
        )
        bom_str = "\ufeff" + xml_body
        bom_file = tmp_path / "rekordbox_bom.xml"
        bom_file.write_bytes(xml_body.encode("utf-8-sig"))

        from_path = rekordbox.parse_rekordbox_xml(bom_file, {"/music": "C:/Music"})
        from_str = rekordbox.parse_rekordbox_xml(bom_str, {"/music": "C:/Music"})
        assert len(from_path) == 1 and from_path[0].rating == 5
        assert len(from_str) == 1 and from_str[0].rating == 5

    def test_read_track_preserves_tags_when_audio_info_length_is_none(self, tmp_path, monkeypatch):
        """Fehlendes audio.info.length (None) darf nicht alle gelesenen ID3/FLAC-Tags wegwerfen."""
        flac = tmp_path / "broken_len.flac"
        flac.write_bytes(b"fLaC")

        class _FakeInfo:
            length = None

        class _FakeAudio(dict):
            info = _FakeInfo()

        fake = _FakeAudio({"title": ["Darkness"], "artist": ["VRTGØ"], "bpm": ["158"], "initialkey": ["5A"]})
        monkeypatch.setattr("mutagen.File", lambda _p: fake)

        tr = rekordbox._read_track(flac)
        assert tr.title == "Darkness"
        assert tr.artist == "VRTGØ"
        assert tr.bpm == 158.0
        assert tr.key == "5A"
        assert tr.duration_s == 0.0

    def test_render_set_xml_quotes_and_normalizes_fallback_location(self):
        """Fallback-Location in render_set_xml muss Sonderzeichen (#, Leerzeichen) & NFD-Umlaute kodieren."""
        nfd_name = unicodedata.normalize("NFD", "Überrest #1 [Hard Edit].wav")
        entry = dj_export.Entry(
            path=Path(f"relative/{nfd_name}"),
            artist="Überrest",
            title="Track #1",
            bpm=160.0,
            camelot="5A",
            duration_s=210.0,
        )
        xml_str = render_set_xml(dj_export.Playlist(entries=[entry]), name="Peaktime #1", path_map=None)
        root = ET.fromstring(xml_str)
        loc = root.find("COLLECTION/TRACK").get("Location")
        assert "#" not in loc
        assert " " not in loc
        assert "%23" in loc

    def test_extract_string_tags_survives_invalid_utf8_in_one_m4a_tag(self):
        """Defekte UTF-8-Bytes in einem M4A-Freeform-Tag dürfen die übrigen Tags nicht abbrechen."""
        fake_m4a = {
            cues._m4a_freeform_key(cues.FIRST_KICK_TAG): [b"\xff\xfe\xfd"],  # ungültiges UTF-8
            cues._m4a_freeform_key(cues.DROP_TAG): [b"32.500"],
            cues._m4a_freeform_key("SCDIGGER_LUFS"): [b"-6.2"],
        }
        got = cues.extract_string_tags(
            fake_m4a, ".m4a", (cues.FIRST_KICK_TAG, cues.DROP_TAG, "SCDIGGER_LUFS")
        )
        assert got[cues.DROP_TAG] == "32.500"
        assert got["SCDIGGER_LUFS"] == "-6.2"

    def test_apply_cue_result_rejects_nan_in_cues_json_and_breakdown_ratio(self, tmp_path):
        """apply_cue_result darf kein ungültiges JSON ('NaN') in rb_cues speichern."""
        db_path = tmp_path / "tracks.sqlite"
        with TrackDB(db_path) as db:
            rec = db.upsert_track(TrackRecord(path="/music/inbox/t.wav", mtime=1.0, size=100, status=TrackStatus.INBOX))
            job_id = db.enqueue_job(rec.id, "cues")
            ok_nan_cue = cues.apply_cue_result(
                db,
                job_id,
                {"cues": [{"name": "Drop", "time": 32.0, "confidence": float("nan")}], "breakdown_ratio": 0.2},
            )
            assert ok_nan_cue is False
            ok_nan_ratio = cues.apply_cue_result(
                db,
                job_id,
                {"cues": [{"name": "Drop", "time": 32.0}], "breakdown_ratio": float("nan")},
            )
            assert ok_nan_ratio is False

    def test_dj_export_write_m3u8_sanitizes_newlines_in_metadata(self, tmp_path):
        """Zeilenumbrüche in Artist/Titel dürfen in dj_export._write_m3u8 keine M3U-Zeilen injizieren."""
        e = dj_export.Entry(
            path=tmp_path / "track.wav",
            artist="Artist\n#EXT-X-KEY:METHOD=AES-128",
            title="Track\r\nEvil",
            bpm=160.0,
            camelot="5A",
            duration_s=180.0,
        )
        pl = dj_export.Playlist(entries=[e], transitions=[], segments=1)
        out = dj_export._write_m3u8(pl, tmp_path / "set.m3u8", title="Set\nInjected")
        lines = out.read_text(encoding="utf-8").strip().splitlines()
        assert not any(ln.startswith("#EXT-X-KEY") for ln in lines)
        assert len(lines) == 4  # #EXTM3U, #PLAYLIST, #EXTINF, path

    def test_build_export_txt_keeps_one_line_per_track_despite_newlines(self):
        """Zeilenumbrüche im Track-Titel/Artist/Genre dürfen das zeilenbasierte Export-TXT nicht brechen."""
        t = _mk_track(
            id=1,
            title="Banger\n(Hard Edit)",
            artist="DJ\r\nNoise",
            url="https://soundcloud.com/dj/banger",
            genre="Schranz\n160",
            download_kind=DownloadKind.NATIVE,
        )
        txt = output.build_export_txt([t])
        track_lines = [ln for ln in txt.splitlines() if "https://soundcloud.com/dj/banger" in ln]
        assert len(track_lines) == 1
        assert track_lines[0].startswith("[Schranz 160]  |  DJ Noise - Banger (Hard Edit)  |  ")

    def test_fmt_track_handles_partial_quality_report_and_missing_clipping_metrics(self):
        """Partieller quality_report darf keinen KeyError werfen; fehlende LRA/Peak nicht als 'None' zeigen."""
        t = _mk_track(
            id=2,
            title="Brickwall <Hard>",
            artist="A & B",
            url="https://soundcloud.com/a/b",
            download_kind=DownloadKind.NATIVE,
        )
        t.quality_report = {"ok": True, "clipped": True}  # ohne ext/bitrate_kbps/LRA/Peak
        formatted = output._fmt_track(t)
        assert "None LU" not in formatted
        assert "None dBFS" not in formatted

    def test_send_telegram_photo_truncation_keeps_valid_html(self, monkeypatch):
        """Abschneiden langer HTML-Captions bei 1024 Zeichen darf kein offenes HTML-Tag hinterlassen."""
        sent: list[dict] = []

        def _fake_call(token, method, **kwargs):
            sent.append({"method": method, "kwargs": kwargs})
            return {"ok": True}

        monkeypatch.setattr(output, "telegram_call", _fake_call)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
        cfg = Config(raw={})
        # Baut eine Caption, bei der Position 1024 exakt mitten in '<a href="https://example.com">Link</a>' liegt
        caption = "<b>" + ("A" * 1010) + '</b> <a href="https://example.com/track">Link</a>'
        output.send_telegram_photo(cfg, b"\x89PNG", caption=caption)

        photo_call = next(c for c in sent if c["method"] == "sendPhoto")
        short = photo_call["kwargs"]["data"]["caption"]
        assert len(short) <= 1024
        # Darf nicht mit einem ungeschlossenen '<...' Tag enden
        assert short.count("<") == short.count(">")
        assert short.count("<b>") == short.count("</b>")
        assert short.count("<a ") == short.count("</a>")


# ==================================================================
# 5. End-to-End-Integrationstests (Pipeline-Kette)
# ==================================================================
class TestPipelineIntegrationEdgeCases:
    def test_finalize_quality_survives_na_bitrate_and_ebur128_timeout(self, tmp_path, monkeypatch):
        """Integration: finalize_quality -> check_file (bit_rate='N/A' + ebur128-Timeout) -> normalize_inbox_file."""
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        sr = 44100
        rng = np.random.default_rng(7)
        sig = (rng.uniform(-0.3, 0.3, size=(sr * 2, 2))).astype(np.float32)
        wav = _make_wav(inbox / "[555] DJ - Schranz.wav", sig, sr=sr)

        monkeypatch.setattr(quality, "probe", lambda _p: {
            "streams": [{"codec_name": "pcm_s16le", "sample_fmt": "s16", "sample_rate": "44100", "bit_rate": "N/A"}],
            "format": {"format_name": "wav", "duration": "120.0", "bit_rate": "1411200"},
        })
        monkeypatch.setattr(quality, "spectral_cutoff_hz", lambda *_a, **_kw: 21500.0)
        monkeypatch.setattr(
            quality,
            "_run",
            lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=180)),
        )

        cfg = Config(raw={
            "quality": dict(CFG["quality"]),
            "fingerprint": {"check_downloads": False},
            "loudness": {"normalize_inbox": True, "target_lufs": -8.5},
        })
        track = _mk_track(id=555, title="Schranz", artist="DJ", url="https://sc/555")
        kept = output.finalize_quality(track, wav, inbox, cfg)
        assert kept == wav
        assert track.quality_report is not None and track.quality_report["ok"] is True
        assert track.problems == []

    def test_collection_db_sc_id_prefix_and_bpm_tag_integration(self, tmp_path):
        """Integration: TrackDB-Sammlungsindex mit [sc_id]-Dateiname erkennt Re-Upload mit (160 BPM)."""
        db_path = tmp_path / "tracks.sqlite"
        with TrackDB(db_path) as db:
            db.upsert_track(TrackRecord(
                path="/music/Schranz/[777888] Überrest - Für immer.wav",
                mtime=100.0,
                size=1024,
                status=TrackStatus.ARCHIVE,
                duration=210.0,
            ))
            coll = Collection(tmp_path / "unused", db=db, duration_fn=None)

        incoming = _mk_track(
            id=999111,
            title="Fuer Immer (160 BPM)",
            artist="Ueberrest",
            url="https://sc/999111",
            duration_ms=212_000,
        )
        assert coll.find_duplicate(incoming) == "[777888] Überrest - Für immer.wav"

    def test_inbox_scan_write_and_parse_rekordbox_xml_with_control_chars_and_nfd(self, tmp_path):
        """Integration: NFD-Dateiname + Steuerzeichen im ID3-Tag + Cue-Tags -> write_rekordbox_xml -> parse_rekordbox_xml."""
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        nfd_file = inbox / unicodedata.normalize("NFD", "[42] Überrest - Hölle #1.wav")
        sr = 44100
        sig = np.zeros((sr, 2), dtype=np.float32)
        _make_wav(nfd_file, sig, sr=sr)

        assert organize.write_tags(
            nfd_file,
            artist="Überrest",
            title="Höll\x07e #1",
            bpm=160.0,
            key_camelot="5A",
            key_name="Cm",
            loudness={"integrated_lufs": -6.2, "true_peak_dbfs": 0.4, "loudness_range_lu": 4.1},
        )
        assert cues.write_cue_tags(nfd_file, first_kick_s=1.5, drop_s=31.5)

        xml_out = tmp_path / "rekordbox.xml"
        cfg = Config(raw={
            "download": {"inbox_dir": str(inbox)},
            "rekordbox": {
                "xml_enabled": True,
                "xml_path": str(xml_out),
                "path_map": {str(inbox): "C:/Music/Inbox"},
                "cues_enabled": True,
                "compact_style_comments": True,
            },
        })
        written = rekordbox.write_rekordbox_xml(cfg)
        assert written == xml_out
        parsed = rekordbox.parse_rekordbox_xml(xml_out, {str(inbox): "C:/Music/Inbox"})
        assert len(parsed) == 1
        assert parsed[0].bpm == 160.0
        assert parsed[0].key == "5A"
        assert any(c["name"] == "First Kick" for c in parsed[0].cues)

