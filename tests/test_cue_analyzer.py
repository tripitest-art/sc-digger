"""Unit-Tests für sc_digger/cue_analyzer.py mit synthetischen Audio-Fixtures."""
from __future__ import annotations

import json
import math
import wave
from pathlib import Path

import numpy as np
import pytest

from sc_digger.cue_analyzer import (
    ANALYSIS_SR,
    CueAnalyzerConfig,
    analyze_audio_array,
    analyze_audio_file,
    main as analyzer_main,
    quantize_to_bar_grid,
)


def _synth_schranz_track(
    *,
    bpm: float = 158.0,
    sr: int = ANALYSIS_SR,
    n_bars: int = 40,
    buildup_range: tuple[int, int] | None = (8, 16),
    outro_start: int | None = 32,
    halftime_accent: bool = False,
    seed: int = 42,
) -> np.ndarray:
    """Synthetisiert ein deterministisches Mono-Schranz-Signal (reines NumPy, ohne Dateien).

    - Kick + 55-Hz-Sub-Bass auf jedem Beat (4/4), außer in Build-up und Outro.
    - Im Build-up steigt ein bandbegrenzter Mid/High-Riser/Hi-Hat-Fluss (2–8 kHz) deutlich an.
    - ``halftime_accent=True`` betont Schläge 1 & 3 (78–80 BPM), um Halbzeit-Fehlmessungen zu testen.
    """
    rng = np.random.default_rng(seed)
    beat_s = 60.0 / bpm
    bar_s = 4.0 * beat_s
    total_samples = int(round(n_bars * bar_s * sr))
    y = np.zeros(total_samples, dtype=np.float64)

    # Einmalige Kick-Hüllkurve (Pitch-Sweep 135 Hz -> 52 Hz, 180 ms)
    kick_len = int(0.18 * sr)
    tk = np.arange(kick_len, dtype=np.float64) / sr
    freq_sweep = 52.0 + 85.0 * np.exp(-tk / 0.025)
    phase_kick = 2.0 * np.pi * np.cumsum(freq_sweep) / sr
    kick = np.sin(phase_kick) * np.exp(-tk / 0.065)

    # Kurzer Hi-Hat-Impuls (Hochpass-Rauschen, 45 ms)
    hat_len = int(0.045 * sr)
    th = np.arange(hat_len, dtype=np.float64) / sr
    raw_hat = rng.standard_normal(hat_len)
    # Einfacher 1.-Ordnung-Hochpass (Differenz) schiebt Energie in den Bereich > 2 kHz
    hi_hat = np.diff(raw_hat, prepend=0.0)
    hi_hat = np.diff(hi_hat, prepend=0.0)
    hi_hat = hi_hat / (np.max(np.abs(hi_hat)) + 1e-9) * np.exp(-th / 0.012)

    total_beats = n_bars * 4
    for beat_idx in range(total_beats):
        bar_idx = beat_idx // 4
        in_buildup = buildup_range is not None and buildup_range[0] <= bar_idx < buildup_range[1]
        in_outro = outro_start is not None and bar_idx >= outro_start

        pos = int(round(beat_idx * beat_s * sr))
        if pos >= total_samples:
            break

        if not in_buildup and not in_outro:
            end_k = min(total_samples, pos + kick_len)
            gain = 1.0
            if halftime_accent:
                # Starker Akzent auf Beat 1 & 3 (Halbzeit), weichere 2 & 4
                gain = 1.15 if (beat_idx % 2 == 0) else 0.40
            y[pos:end_k] += gain * kick[: end_k - pos]

            # Sub-Bass-Bett (55 Hz) im Main-/Intro-Teil
            seg_len = min(total_samples - pos, int(round(beat_s * sr)))
            t_seg = np.arange(seg_len, dtype=np.float64) / sr
            sub_gain = 0.55 if not halftime_accent else (0.60 if beat_idx % 2 == 0 else 0.25)
            y[pos : pos + seg_len] += sub_gain * np.sin(2.0 * np.pi * 55.0 * t_seg)

        # Offbeat-Hi-Hat (leichte Grundtextur im Main/Outro)
        off_pos = int(round((beat_idx + 0.5) * beat_s * sr))
        if off_pos < total_samples and not in_buildup:
            end_h = min(total_samples, off_pos + hat_len)
            hat_gain = 0.16 if not in_outro else 0.12
            y[off_pos:end_h] += hat_gain * hi_hat[: end_h - off_pos]

        # Build-up: kein Sub-Bass, aber ansteigender Mid/High-Flux (16tel-Snare/Noise-Riser)
        if in_buildup and buildup_range is not None:
            progress = (bar_idx - buildup_range[0]) / max(1, (buildup_range[1] - buildup_range[0] - 1))
            subdivisions = 4 if progress >= 0.5 else 2
            for sub_i in range(subdivisions):
                s_pos = int(round((beat_idx + sub_i / subdivisions) * beat_s * sr))
                if s_pos < total_samples:
                    end_h = min(total_samples, s_pos + hat_len)
                    riser_gain = 0.25 + 0.65 * progress
                    y[s_pos:end_h] += riser_gain * hi_hat[: end_h - s_pos]

    peak = float(np.max(np.abs(y))) or 1.0
    return (0.9 * y / peak).astype(np.float32)


def _write_wav(path: Path, audio: np.ndarray, sr: int = ANALYSIS_SR) -> Path:
    pcm = np.clip(audio, -1.0, 1.0)
    pcm_i16 = (pcm * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm_i16.tobytes())
    return path


def test_standard_schranz_detects_all_sections_on_8bar_grid():
    bpm = 158.0
    audio = _synth_schranz_track(bpm=bpm, n_bars=40, buildup_range=(8, 16), outro_start=32)
    cfg = CueAnalyzerConfig(bpm_min=148.0, bpm_max=170.0, quantize_bars=8, min_confidence=0.50)

    res = analyze_audio_array(audio, ANALYSIS_SR, config=cfg)

    assert res.bpm is not None
    assert abs(res.bpm - bpm) <= 1.0
    assert not res.fallback_used
    assert res.overall_confidence >= 0.50

    by_kind = {c.kind: c for c in res.cues}
    assert {"intro", "buildup", "drop", "outro"} <= set(by_kind)

    bar_s = 4.0 * (60.0 / res.bpm)
    assert by_kind["intro"].bar_index == 0
    assert by_kind["buildup"].bar_index == 8
    assert by_kind["drop"].bar_index == 16
    assert by_kind["outro"].bar_index == 32

    # Alle Zeitpunkte liegen auf dem 8-Bar-Raster und sind streng aufsteigend
    starts = [c.start_s for c in res.cues]
    assert starts == sorted(starts) and len(starts) == len(set(starts))
    for cue in res.cues:
        assert cue.bar_index % 8 == 0
        expected_s = round(res.grid_anchor_s + cue.bar_index * bar_s, 3)
        assert abs(cue.start_s - expected_s) <= 0.002


def test_quantize_bars_4_vs_8_raster():
    # Drop nach 12 Takten (Build-up Takte 8..12, Drop bei Takt 12)
    audio = _synth_schranz_track(bpm=160.0, n_bars=36, buildup_range=(8, 12), outro_start=28)

    res4 = analyze_audio_array(
        audio, ANALYSIS_SR, config=CueAnalyzerConfig(quantize_bars=4, min_confidence=0.50)
    )
    res8 = analyze_audio_array(
        audio, ANALYSIS_SR, config=CueAnalyzerConfig(quantize_bars=8, min_confidence=0.50)
    )

    drop4 = next(c for c in res4.cues if c.kind == "drop")
    drop8 = next(c for c in res8.cues if c.kind == "drop")

    assert all(c.bar_index % 4 == 0 for c in res4.cues)
    assert all(c.bar_index % 8 == 0 for c in res8.cues)
    assert drop4.bar_index == 12
    assert drop8.bar_index in (8, 16)


def test_halftime_protection_lifts_to_schranz_range():
    bpm = 156.0
    audio = _synth_schranz_track(
        bpm=bpm, n_bars=32, buildup_range=(8, 16), outro_start=24, halftime_accent=True
    )
    cfg = CueAnalyzerConfig(bpm_min=148.0, bpm_max=170.0, quantize_bars=8, min_confidence=0.50)

    res = analyze_audio_array(audio, ANALYSIS_SR, config=cfg)

    assert res.bpm is not None
    assert 148.0 <= res.bpm <= 170.0
    assert abs(res.bpm - bpm) <= 1.5


def test_flat_loop_track_triggers_confidence_fallback():
    # Durchgehender 160-BPM-Loop ohne Breakdown/Drop und ohne Sub-Bass-Outro
    audio = _synth_schranz_track(bpm=160.0, n_bars=32, buildup_range=None, outro_start=None)
    cfg = CueAnalyzerConfig(bpm_min=148.0, bpm_max=170.0, quantize_bars=8, min_confidence=0.55)

    res = analyze_audio_array(audio, ANALYSIS_SR, config=cfg)

    assert res.bpm is not None
    assert abs(res.bpm - 160.0) <= 1.0
    assert res.fallback_used is True

    kinds = [c.kind for c in res.cues]
    assert "drop" not in kinds
    assert "buildup" not in kinds
    assert "intro" in kinds
    assert "outro" in kinds


def test_high_min_confidence_drops_uncertain_sections():
    audio = _synth_schranz_track(bpm=158.0, n_bars=32, buildup_range=(8, 16), outro_start=24)
    cfg = CueAnalyzerConfig(quantize_bars=8, min_confidence=0.999)

    res = analyze_audio_array(audio, ANALYSIS_SR, config=cfg)

    assert res.fallback_used is True
    kinds = {c.kind for c in res.cues}
    assert "drop" not in kinds
    assert "buildup" not in kinds
    assert "intro" in kinds


def test_silence_and_short_audio_never_raise():
    silent = np.zeros(ANALYSIS_SR * 10, dtype=np.float32)
    res_silent = analyze_audio_array(silent, ANALYSIS_SR)
    assert res_silent.bpm is None
    assert res_silent.cues == ()
    assert res_silent.fallback_used is True

    short = np.ones(ANALYSIS_SR * 2, dtype=np.float32) * 0.5
    res_short = analyze_audio_array(short, ANALYSIS_SR)
    assert res_short.cues == ()
    assert res_short.fallback_used is True


def test_missing_file_returns_empty_result(tmp_path):
    res = analyze_audio_file(tmp_path / "gibt-es-nicht.wav")
    assert res.bpm is None
    assert res.cues == ()
    assert res.fallback_used is True


def test_quantize_to_bar_grid_clamping_and_steps():
    # 150 BPM -> Beat = 0.4 s, Bar = 1.6 s, 8 Bars = 12.8 s
    q_s, bar = quantize_to_bar_grid(13.1, 0.0, 150.0, quantize_bars=8, duration_s=60.0)
    assert bar == 8
    assert math.isclose(q_s, 12.8, abs_tol=1e-3)

    # Überschreitet duration_s -> eine Stufe zurück
    q_end, bar_end = quantize_to_bar_grid(25.0, 0.0, 150.0, quantize_bars=8, duration_s=20.0)
    assert bar_end == 8
    assert math.isclose(q_end, 12.8, abs_tol=1e-3)


def test_config_from_config_is_backward_compatible():
    empty = CueAnalyzerConfig.from_config({})
    assert empty.bpm_min == 148.0
    assert empty.bpm_max == 170.0
    assert empty.quantize_bars == 8
    assert empty.min_confidence == 0.55

    custom = CueAnalyzerConfig.from_config(
        {"cues": {"bpm_min": 150, "bpm_max": 166, "quantize_bars": 4, "min_confidence": 0.7}}
    )
    assert custom.bpm_min == 150.0
    assert custom.bpm_max == 166.0
    assert custom.quantize_bars == 4
    assert custom.min_confidence == 0.7

    # Ungültige Werte fallen sicher auf Defaults zurück
    broken = CueAnalyzerConfig.from_config(
        {"cues": {"bpm_min": 180, "bpm_max": 150, "quantize_bars": 6, "min_confidence": "kaputt"}}
    )
    assert broken.bpm_min == 148.0 and broken.bpm_max == 170.0
    assert broken.quantize_bars == 8
    assert broken.min_confidence == 0.55


def test_analyzer_cli_json_and_missing_file(tmp_path, capsys):
    wav_path = _write_wav(
        tmp_path / "schranz_158.wav",
        _synth_schranz_track(bpm=158.0, n_bars=32, buildup_range=(8, 16), outro_start=24),
    )

    rc = analyzer_main([str(wav_path), "--quantize-bars", "8", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["bpm"] is not None
    assert 156.0 <= payload["bpm"] <= 160.0
    assert any(c["kind"] == "drop" for c in payload["cues"])

    rc_missing = analyzer_main([str(tmp_path / "fehlt.wav")])
    assert rc_missing == 1
