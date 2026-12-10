"""Automatische Cue-Erkennung für Schranz / Hard Techno (150–165 BPM).

Entkoppeltes Analyse-Modul auf reiner NumPy/SciPy-Basis (bewusst numba-frei, um
JIT-Hänger im Container zu vermeiden; siehe ``analysis.py``). Erkennt:
- Beat-/Bar-Grid im Bereich 148–170 BPM inkl. Halbzeit-Schutz (~75–85 BPM → ×2)
- Sub-Bass-Energie (~20–120 Hz) getrennt von Mid/High-Flux (~1,5–10+ kHz)
- Strukturelle Sektionen: Intro, Build-up, Drop, Outro
- Quantisierung aller Cue-Zeitpunkte auf ein konfigurierbares 4- oder 8-Bar-Raster
- Confidence-Score & Fallback: Bei flachen/durchgehenden Tracks werden nur
  zuverlässige Marker (Intro / Outro) gesetzt statt unsichere Drops zu raten.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

import numpy as np

from sc_digger import analysis
from sc_digger.quality import LOCAL_ONLY

log = logging.getLogger(__name__)

# 22.050 Hz liefert Nyquist = 11.025 Hz: deckt Sub-Bass (20–120 Hz) und Mid/High-Flux
# (1,5–10+ kHz) vollständig ab und hält STFT-Speicher/Laufzeit auch bei 8-Minuten-Tracks klein.
ANALYSIS_SR = 22050
_STFT_N_FFT = 2048
_STFT_HOP = 256  # ~11,6 ms Auflösung bei 22.050 Hz

SECTION_LABELS: dict[str, str] = {
    "intro": "Intro",
    "buildup": "Build-up",
    "drop": "Drop",
    "outro": "Outro",
}


def _finite_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _valid_quantize_bars(value: Any, default: int = 8) -> int:
    if isinstance(value, bool):
        return default
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return v if v in (4, 8) else default


@dataclass(frozen=True)
class CueAnalyzerConfig:
    """Konfiguration der automatischen Cue-Erkennung (rückwärtskompatible Defaults)."""

    bpm_min: float = 148.0
    bpm_max: float = 170.0
    quantize_bars: int = 8
    min_confidence: float = 0.55
    beats_per_bar: int = 4
    sub_bass_hz: tuple[float, float] = (20.0, 120.0)
    mid_high_hz: tuple[float, float] = (1500.0, 10000.0)

    def __post_init__(self) -> None:
        if self.bpm_min <= 0 or self.bpm_max <= self.bpm_min:
            raise ValueError(
                f"Ungültiger BPM-Bereich: bpm_min={self.bpm_min}, bpm_max={self.bpm_max}"
            )
        if self.quantize_bars not in (4, 8):
            raise ValueError(
                f"quantize_bars muss 4 oder 8 sein, erhalten: {self.quantize_bars}"
            )
        if not (0.0 <= self.min_confidence <= 1.0):
            raise ValueError(
                f"min_confidence muss in [0.0, 1.0] liegen, erhalten: {self.min_confidence}"
            )
        if self.beats_per_bar < 1:
            raise ValueError(f"beats_per_bar muss >= 1 sein, erhalten: {self.beats_per_bar}")

    @classmethod
    def from_config(cls, cfg: Any = None) -> "CueAnalyzerConfig":
        """Liest den Abschnitt ``cues`` defensiv aus Config oder Mapping; fehlende Keys -> Default."""
        raw: Mapping[str, Any] = {}
        if cfg is not None:
            candidate = getattr(cfg, "raw", cfg)
            if isinstance(candidate, Mapping):
                cues_section = candidate.get("cues")
                if isinstance(cues_section, Mapping):
                    raw = cues_section

        bpm_min = _finite_float(raw.get("bpm_min"), cls.bpm_min)
        bpm_max = _finite_float(raw.get("bpm_max"), cls.bpm_max)
        if bpm_min <= 0 or bpm_max <= bpm_min:
            bpm_min, bpm_max = cls.bpm_min, cls.bpm_max

        quantize_bars = _valid_quantize_bars(raw.get("quantize_bars"), cls.quantize_bars)
        min_conf = _finite_float(raw.get("min_confidence"), cls.min_confidence)
        min_conf = max(0.0, min(1.0, min_conf))

        return cls(
            bpm_min=bpm_min,
            bpm_max=bpm_max,
            quantize_bars=quantize_bars,
            min_confidence=min_conf,
        )


@dataclass(frozen=True)
class CuePoint:
    """Einzelner erkannter und auf das Bar-Raster quantisierter Cue-Punkt."""

    kind: str           # "intro" | "buildup" | "drop" | "outro"
    label: str          # "Intro" | "Build-up" | "Drop" | "Outro"
    start_s: float      # quantisierte Zeit in Sekunden (>= 0.0, auf ms gerundet)
    raw_start_s: float  # unquantisierte Erkennungszeit in Sekunden
    bar_index: int      # Taktindex relativ zum Beatgrid-Anker
    confidence: float   # 0.0..1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "start_s": self.start_s,
            "raw_start_s": self.raw_start_s,
            "bar_index": self.bar_index,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class CueAnalysisResult:
    """Gesamtergebnis der Cue-Analyse eines Tracks."""

    bpm: float | None
    bpm_confidence: float
    bpm_octave_corrected: bool
    grid_anchor_s: float
    duration_s: float
    overall_confidence: float
    fallback_used: bool
    cues: tuple[CuePoint, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bpm": self.bpm,
            "bpm_confidence": self.bpm_confidence,
            "bpm_octave_corrected": self.bpm_octave_corrected,
            "grid_anchor_s": self.grid_anchor_s,
            "duration_s": self.duration_s,
            "overall_confidence": self.overall_confidence,
            "fallback_used": self.fallback_used,
            "cues": [c.to_dict() for c in self.cues],
        }


def _empty_result(duration_s: float = 0.0) -> CueAnalysisResult:
    return CueAnalysisResult(
        bpm=None,
        bpm_confidence=0.0,
        bpm_octave_corrected=False,
        grid_anchor_s=0.0,
        duration_s=round(max(0.0, duration_s), 3),
        overall_confidence=0.0,
        fallback_used=True,
        cues=(),
    )


def _decode_audio(path: Path, sr: int = ANALYSIS_SR) -> np.ndarray | None:
    """Dekodiert eine Audiodatei einmalig per ffmpeg nach Mono-Float32-PCM."""
    if not path.is_file():
        return None
    cmd = [
        "ffmpeg", "-v", "error", *LOCAL_ONLY,
        "-i", str(path),
        "-ac", "1", "-ar", str(sr), "-f", "f32le", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=180)
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode(errors="replace").strip()[:300]
            log.warning(
                "ffmpeg-Dekodierung fehlgeschlagen für %s (Exit-Code %d): %s",
                path.name,
                proc.returncode,
                err,
            )
            return None
        if not proc.stdout:
            return None
        audio = np.frombuffer(proc.stdout, dtype=np.float32).copy()
        if audio.size < sr:
            return None
        return audio
    except Exception as exc:  # noqa: BLE001 – Analyse darf Pipeline nie abbrechen
        log.warning("Audio-Dekodierung fehlgeschlagen für %s: %s", path, exc)
        return None


def _select_tempo_window(audio: np.ndarray, sr: int, max_seconds: float = 90.0) -> np.ndarray:
    """Wählt ein energiereiches Fenster (bis max_seconds) für stabile BPM-Erkennung."""
    max_samples = int(max_seconds * sr)
    if audio.size <= max_samples:
        return audio
    # Bevorzugt einen Ausschnitt ab 15 s (umgeht kicklose Intros); falls dieser sehr leise ist,
    # wird das lauteste Fenster im Track gewählt.
    start = min(int(15.0 * sr), max(0, audio.size - max_samples))
    candidate = audio[start : start + max_samples]
    full_rms = float(np.sqrt(np.mean(audio.astype(np.float64) ** 2)))
    cand_rms = float(np.sqrt(np.mean(candidate.astype(np.float64) ** 2)))
    if full_rms > 0 and cand_rms >= full_rms * 0.5:
        return candidate

    step = max(1, int(10.0 * sr))
    best_start = 0
    best_rms = -1.0
    for pos in range(0, audio.size - max_samples + 1, step):
        seg = audio[pos : pos + max_samples]
        rms = float(np.sqrt(np.mean(seg.astype(np.float64) ** 2)))
        if rms > best_rms:
            best_rms = rms
            best_start = pos
    return audio[best_start : best_start + max_samples]


def _estimate_bpm(
    audio: np.ndarray,
    sr: int,
    config: CueAnalyzerConfig,
) -> tuple[float | None, float, bool]:
    """Erkennt Tempo im Zielbereich (Standard 148–170 BPM) inkl. Halbzeit-Schutz.

    Halbzeit-Fehlmessungen (~74–85 BPM) entstehen bei starkem Offbeat- oder Halftime-Akzent
    (Kick auf 1 & 3). Neben ``analysis.detect_tempo(..., snap_to=...)`` fängt ein expliziter
    Oktav-Check Werte im Bereich ``[bpm_min/2, bpm_max/2]`` ab und hebt sie auf ``×2``.
    """
    window = _select_tempo_window(audio, sr)
    hop = _STFT_HOP if sr <= 24000 else 512
    prior_center = 0.5 * (config.bpm_min + config.bpm_max)
    search_lo = max(60.0, config.bpm_min / 2.0 - 5.0)
    search_hi = min(220.0, config.bpm_max + 20.0)

    tempo = analysis.detect_tempo(
        window,
        sr=sr,
        bpm_min=search_lo,
        bpm_max=search_hi,
        hop=hop,
        prior_center=prior_center,
        prior_sigma=18.0,
        prior_weight=0.06,
        snap_to=(config.bpm_min, config.bpm_max),
        snap_min_ratio=0.65,
    )
    if tempo.bpm is None or tempo.bpm <= 0:
        return None, 0.0, False

    bpm = float(tempo.bpm)
    conf = float(max(0.0, min(1.0, tempo.confidence)))
    octave_corrected = tempo.octave in (0, 2)

    # Expliziter Halbzeit- und Doppelzeit-Schutz für das konfigurierte Ziel-Fenster
    if bpm < config.bpm_min and config.bpm_min <= bpm * 2.0 <= config.bpm_max:
        bpm = round(bpm * 2.0, 1)
        octave_corrected = True
    elif bpm > config.bpm_max and config.bpm_min <= bpm / 2.0 <= config.bpm_max:
        bpm = round(bpm / 2.0, 1)
        octave_corrected = True
    elif not (config.bpm_min <= bpm <= config.bpm_max):
        # Fallback: direkte Suche im Zielbereich, falls eine fremde Harmonische (z. B. 3/4) gewann
        in_range = analysis.detect_tempo(
            window,
            sr=sr,
            bpm_min=config.bpm_min,
            bpm_max=config.bpm_max,
            hop=hop,
            prior_center=prior_center,
            prior_sigma=15.0,
            prior_weight=0.04,
        )
        if in_range.bpm is not None and in_range.confidence >= conf * 0.55:
            bpm = float(in_range.bpm)
            conf = float(max(0.0, min(1.0, in_range.confidence)))
            octave_corrected = True

    return round(bpm, 1), round(conf, 3), octave_corrected


def _extract_two_band_features(
    audio: np.ndarray,
    sr: int,
    config: CueAnalyzerConfig,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    """Zerlegt das Spektrogramm in Sub-Bass-Energie (20–120 Hz) und Mid/High-Flux (1,5–10+ kHz).

    Rückgabe: (frame_times, sub_energy, sub_flux, mh_flux, mh_energy_max_ratio_placeholder)
    — exakt: (frame_times, sub_energy, sub_flux, mh_flux, frame_dt).
    """
    n_fft = _STFT_N_FFT if sr <= 24000 else 4096
    hop = _STFT_HOP if sr <= 24000 else 512
    spec = analysis.stft_mag(audio, n_fft=n_fft, hop=hop)
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    n_frames = spec.shape[1]
    frame_dt = hop / float(sr)
    frame_times = np.arange(n_frames, dtype=np.float64) * frame_dt

    sub_lo, sub_hi = config.sub_bass_hz
    sub_mask = (freqs >= sub_lo) & (freqs <= sub_hi)
    if not np.any(sub_mask):
        sub_mask = freqs <= max(sub_hi, freqs[1] if freqs.size > 1 else 120.0)

    nyquist = sr / 2.0
    mh_lo = min(config.mid_high_hz[0], nyquist * 0.6)
    mh_hi = min(config.mid_high_hz[1], nyquist)
    mh_mask = (freqs >= mh_lo) & (freqs <= mh_hi)
    if not np.any(mh_mask):
        mh_mask = freqs >= mh_lo

    sub_band = spec[sub_mask, :].astype(np.float64)
    sub_energy = np.sqrt(np.mean(sub_band ** 2, axis=0))
    sub_flux = np.maximum(0.0, np.diff(sub_energy, prepend=sub_energy[0]))

    mh_band = spec[mh_mask, :].astype(np.float64)
    mh_log = np.log1p(100.0 * mh_band)
    mh_flux = np.maximum(0.0, np.diff(mh_log, axis=1, prepend=mh_log[:, :1])).mean(axis=0)

    return frame_times, sub_energy, sub_flux, mh_flux, frame_dt


def _estimate_grid_anchor(
    frame_times: np.ndarray,
    sub_energy: np.ndarray,
    sub_flux: np.ndarray,
    bpm: float,
    frame_dt: float,
) -> float:
    """Bestimmt den Beatgrid-Anker (erster stabiler Kick-Einsatz auf dem Beat-Raster).

    Faltet den Sub-Bass-Onset-Flux modulo ``beat_s``, um die Beat-Phase sub-beat-genau zu
    finden, und sucht anschließend den ersten Beat einer zusammenhängenden Kick-Strecke.
    """
    if frame_times.size == 0 or bpm <= 0:
        return 0.0

    beat_s = 60.0 / bpm
    n_bins = max(8, int(round(beat_s / frame_dt)))
    phase_idx = np.floor((frame_times % beat_s) / beat_s * n_bins).astype(int)
    phase_idx = np.clip(phase_idx, 0, n_bins - 1)

    hist = np.bincount(phase_idx, weights=sub_flux, minlength=n_bins)
    # Leichte zirkuläre Glättung über 3 Nachbar-Bins gegen Einzel-Frame-Jitter
    smooth = np.roll(hist, -1) * 0.25 + hist * 0.5 + np.roll(hist, 1) * 0.25
    best_bin = int(np.argmax(smooth))
    phase_s = (best_bin / float(n_bins)) * beat_s

    duration_s = float(frame_times[-1]) + frame_dt
    n_beats = int(math.floor((duration_s - phase_s) / beat_s)) + 1
    if n_beats <= 0:
        return round(phase_s, 3)

    p90_sub = float(np.percentile(sub_energy, 90)) if sub_energy.size else 0.0
    if p90_sub <= 1e-9:
        return round(phase_s, 3)

    # Energie je Beat-Fenster [t - 0.15*beat, t + 0.5*beat]
    beat_active = np.zeros(n_beats, dtype=bool)
    for b in range(n_beats):
        t = phase_s + b * beat_s
        i0 = max(0, int(round((t - 0.1 * beat_s) / frame_dt)))
        i1 = min(sub_energy.size, int(round((t + 0.55 * beat_s) / frame_dt)) + 1)
        if i1 > i0 and float(np.max(sub_energy[i0:i1])) >= p90_sub * 0.30:
            beat_active[b] = True

    # Erster Beat mit mindestens 4 aufeinanderfolgenden aktiven Beats (Filter gegen Einzel-Impulse)
    min_run = min(4, n_beats)
    run_len = 0
    for b in range(n_beats):
        if beat_active[b]:
            run_len += 1
            if run_len >= min_run:
                first_beat = b - min_run + 1
                anchor = phase_s + first_beat * beat_s
                # Ist der Anker nur minimal hinter 0.0 (< halber Beat), sauber bei 0.0 belassen,
                # wenn schon ab Sekunde 0 Energie anliegt.
                if first_beat == 0 and anchor < 0.05:
                    anchor = 0.0
                return round(max(0.0, anchor), 3)
        else:
            run_len = 0

    return round(max(0.0, phase_s), 3)


def quantize_to_bar_grid(
    event_s: float,
    grid_anchor_s: float,
    bpm: float,
    *,
    quantize_bars: int = 8,
    beats_per_bar: int = 4,
    duration_s: float | None = None,
) -> tuple[float, int]:
    """Quantisiert einen Zeitpunkt (Sekunden) auf ein 4- oder 8-Bar-Raster ab ``grid_anchor_s``.

    Rückgabe: ``(quantisierte_sekunden, bar_index)`` mit ``start_s >= 0.0`` (und ``<= duration_s``,
    falls angegeben).
    """
    if not (math.isfinite(event_s) and math.isfinite(grid_anchor_s) and math.isfinite(bpm)):
        return max(0.0, round(float(event_s) if math.isfinite(event_s) else 0.0, 3)), 0
    if bpm <= 0 or quantize_bars <= 0 or beats_per_bar <= 0:
        return max(0.0, round(float(event_s), 3)), 0

    bar_s = (60.0 / bpm) * beats_per_bar
    offset_bars = (event_s - grid_anchor_s) / bar_s
    q_bar = max(0, int(round(offset_bars / quantize_bars)) * quantize_bars)
    quantized_s = grid_anchor_s + q_bar * bar_s

    if duration_s is not None and math.isfinite(duration_s) and duration_s > 0:
        while quantized_s > duration_s and q_bar >= quantize_bars:
            q_bar -= quantize_bars
            quantized_s = grid_anchor_s + q_bar * bar_s
        quantized_s = min(quantized_s, duration_s)

    return round(max(0.0, quantized_s), 3), q_bar


def _bar_profiles(
    frame_times: np.ndarray,
    sub_energy: np.ndarray,
    mh_flux: np.ndarray,
    grid_anchor_s: float,
    bar_s: float,
    duration_s: float,
) -> tuple[np.ndarray, np.ndarray, int]:
    """Aggregiert Sub-Bass-Energie und Mid/High-Flux taktweise ab ``grid_anchor_s``."""
    usable_s = max(0.0, duration_s - grid_anchor_s)
    n_bars = int(math.floor(usable_s / bar_s))
    if n_bars < 1:
        return np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64), 0

    sub_bars = np.zeros(n_bars, dtype=np.float64)
    mh_bars = np.zeros(n_bars, dtype=np.float64)
    for b in range(n_bars):
        t0 = grid_anchor_s + b * bar_s
        t1 = t0 + bar_s
        i0 = int(np.searchsorted(frame_times, t0, side="left"))
        i1 = int(np.searchsorted(frame_times, t1, side="left"))
        if i1 <= i0:
            continue
        sub_bars[b] = float(np.mean(sub_energy[i0:i1]))
        mh_bars[b] = float(np.mean(mh_flux[i0:i1]))

    sub_ref = float(np.percentile(sub_bars, 90)) if n_bars else 0.0
    mh_ref = float(np.percentile(mh_bars, 90)) if n_bars else 0.0
    if sub_ref > 1e-9:
        sub_bars = sub_bars / sub_ref
    if mh_ref > 1e-9:
        mh_bars = mh_bars / mh_ref
    return sub_bars, mh_bars, n_bars


def _find_low_runs(mask: np.ndarray, min_len: int = 2) -> list[tuple[int, int]]:
    """Zusammenhängende True-Abschnitte [start, end) mit mindestens ``min_len`` Takten."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for i, flag in enumerate(mask):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start >= min_len:
                runs.append((start, i))
            start = None
    if start is not None and mask.size - start >= min_len:
        runs.append((start, int(mask.size)))
    return runs


def _detect_buildup_and_drop(
    sub_bars: np.ndarray,
    mh_bars: np.ndarray,
    bpm_confidence: float,
) -> tuple[tuple[int, float] | None, tuple[int, float] | None]:
    """Sucht den prägnantesten (Build-up, Drop)-Übergang anhand Sub-Bass & Mid/High-Flux.

    Ein valider Drop erfordert eine vorausgehende Niedrig-Sub-Bass-Phase (>= 2 Takte unter 0.45)
    gefolgt von einer stabilen Sub-Bass-Rückkehr (>= 4 Takte, Mittelwert >= 0.65). Ein Build-up
    liegt in dieser Niedrig-Sub-Bass-Phase bei spürbarer bzw. steigender Mid/High-Flux-Aktivität.
    """
    n_bars = sub_bars.size
    if n_bars < 10:
        return None, None

    low_runs = _find_low_runs(sub_bars < 0.45, min_len=2)
    best_drop: tuple[int, float] | None = None
    best_buildup: tuple[int, float] | None = None
    best_score = -1.0

    for v_start, v_end in low_runs:
        # Ein reines Outro am Ende erzeugt keinen Drop danach
        if v_end >= n_bars - 3:
            continue
        post_end = min(n_bars, v_end + 4)
        post_sub = float(np.mean(sub_bars[v_end:post_end]))
        if post_sub < 0.65:
            continue

        pre_start = max(v_start, v_end - 4)
        valley_sub = float(np.mean(sub_bars[pre_start:v_end]))
        drop_delta = max(0.0, min(1.0, post_sub - valley_sub))
        if drop_delta < 0.25:
            continue

        # Zusätzlicher Bonus für längere echte Breakdowns (>= 4 Takte)
        valley_len = v_end - v_start
        len_bonus = min(1.0, valley_len / 4.0)
        drop_conf = min(
            1.0,
            0.55 * drop_delta + 0.20 * min(1.0, post_sub) + 0.15 * len_bonus + 0.10 * bpm_confidence,
        )

        # Build-up innerhalb des Tals [v_start, v_end): Mid/High-Flux-Aktivität & Anstieg prüfen
        valley_mh = mh_bars[v_start:v_end]
        mh_mean = float(np.mean(valley_mh)) if valley_mh.size else 0.0
        mh_peak = float(np.max(valley_mh)) if valley_mh.size else 0.0
        buildup_cand: tuple[int, float] | None = None

        if valley_mh.size >= 2 and mh_peak >= 0.30:
            half = max(1, valley_mh.size // 2)
            first_half = float(np.mean(valley_mh[:half]))
            second_half = float(np.mean(valley_mh[half:]))
            rise = max(0.0, second_half - first_half)
            # Beginn des Build-ups: erster Takt im Tal ab dem der Mid/High-Flux deutlich anzieht
            thresh = max(0.25, mh_peak * 0.35)
            above = np.where(valley_mh >= thresh)[0]
            rel_start = int(above[0]) if above.size else 0
            buildup_bar = v_start + rel_start
            if buildup_bar >= v_end:
                buildup_bar = max(v_start, v_end - 2)

            suppression = max(0.0, min(1.0, 1.0 - valley_sub))
            buildup_conf = min(
                1.0,
                0.35 * min(1.0, mh_peak)
                + 0.25 * min(1.0, mh_mean + rise)
                + 0.25 * suppression
                + 0.15 * drop_conf,
            )
            buildup_cand = (buildup_bar, round(buildup_conf, 3))

        score = drop_conf + (0.1 if buildup_cand is not None else 0.0)
        if score > best_score:
            best_score = score
            best_drop = (v_end, round(drop_conf, 3))
            best_buildup = buildup_cand

    return best_buildup, best_drop


def _detect_outro(
    sub_bars: np.ndarray,
    *,
    drop_bar: int | None,
    quantize_bars: int,
    bpm_confidence: float,
) -> tuple[int, float] | None:
    """Erkennt ein Sub-Bass-Outro am Ende oder setzt einen konservativen Mix-Out-Marker."""
    n_bars = sub_bars.size
    if n_bars < max(8, quantize_bars):
        return None

    min_outro_bar = max(
        quantize_bars,
        (drop_bar + quantize_bars) if drop_bar is not None else (n_bars // 2),
    )
    if min_outro_bar >= n_bars - 1:
        return None

    # 1. Echtes Sub-Bass-Outro: anhaltender Sub-Bass-Abfall am Track-Ende (>= 2 Takte)
    high_indices = np.where(sub_bars >= 0.55)[0]
    if high_indices.size > 0:
        last_high = int(high_indices[-1])
        tail_len = n_bars - 1 - last_high
        outro_bar = last_high + 1
        if tail_len >= 2 and outro_bar >= min_outro_bar and outro_bar < n_bars:
            pre_sub = float(np.mean(sub_bars[max(0, outro_bar - 4) : outro_bar]))
            tail_sub = float(np.mean(sub_bars[outro_bar:]))
            contrast = max(0.0, min(1.0, pre_sub - tail_sub))
            conf = min(1.0, 0.55 * contrast + 0.25 * min(1.0, tail_len / 4.0) + 0.20 * bpm_confidence)
            if conf >= 0.45:
                return outro_bar, round(conf, 3)

    # 2. Konservativer Fallback für durchgehende/DJ-freundliche Tracks ohne Bass-Abfall:
    # Mix-Out 8 Takte (bzw. quantize_bars) vor dem Ende, sofern der Track lang genug ist.
    outro_margin = max(quantize_bars, 8) if n_bars >= 24 else quantize_bars
    if n_bars >= outro_margin * 2:
        fallback_bar = n_bars - outro_margin
        if fallback_bar >= min_outro_bar:
            conf = round(min(0.85, 0.55 + 0.30 * bpm_confidence), 3)
            return fallback_bar, conf

    return None


def analyze_audio_array(
    audio: np.ndarray,
    sr: int,
    *,
    config: CueAnalyzerConfig | None = None,
) -> CueAnalysisResult:
    """Analysiert Mono-Audio im Speicher auf Beatgrid, Sub-Bass/Mid-High-Sektionen und Cues.

    Wirft nie bei Stille oder zu kurzen Signalen (liefert dann Fallback/leeres Ergebnis).
    """
    cfg = config or CueAnalyzerConfig()
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if sr <= 0 or arr.size == 0:
        return _empty_result(0.0)

    duration_s = float(arr.size) / float(sr)
    peak = float(np.max(np.abs(arr)))
    if not math.isfinite(peak) or peak < 1e-6 or duration_s < 4.0:
        return _empty_result(duration_s)

    norm_audio = (arr / peak).astype(np.float32)

    # Resampling auf ANALYSIS_SR bei sehr hohen Raten, um STFT-Bandauflösung stabil zu halten
    if sr > 32000:
        norm_audio = analysis.resample(norm_audio, sr, ANALYSIS_SR)
        sr = ANALYSIS_SR

    bpm, bpm_conf, octave_corrected = _estimate_bpm(norm_audio, sr, cfg)
    if bpm is None or bpm <= 0:
        return _empty_result(duration_s)

    frame_times, sub_energy, sub_flux, mh_flux, frame_dt = _extract_two_band_features(
        norm_audio, sr, cfg
    )
    grid_anchor_s = _estimate_grid_anchor(frame_times, sub_energy, sub_flux, bpm, frame_dt)

    bar_s = (60.0 / bpm) * cfg.beats_per_bar
    sub_bars, mh_bars, n_bars = _bar_profiles(
        frame_times, sub_energy, mh_flux, grid_anchor_s, bar_s, duration_s
    )
    if n_bars < 4:
        intro_s, intro_bar = quantize_to_bar_grid(
            grid_anchor_s,
            grid_anchor_s,
            bpm,
            quantize_bars=cfg.quantize_bars,
            beats_per_bar=cfg.beats_per_bar,
            duration_s=duration_s,
        )
        intro_conf = round(min(1.0, 0.5 + 0.5 * bpm_conf), 3)
        return CueAnalysisResult(
            bpm=bpm,
            bpm_confidence=bpm_conf,
            bpm_octave_corrected=octave_corrected,
            grid_anchor_s=grid_anchor_s,
            duration_s=round(duration_s, 3),
            overall_confidence=round(intro_conf * 0.6, 3),
            fallback_used=True,
            cues=(
                CuePoint(
                    kind="intro",
                    label=SECTION_LABELS["intro"],
                    start_s=intro_s,
                    raw_start_s=round(grid_anchor_s, 3),
                    bar_index=intro_bar,
                    confidence=intro_conf,
                ),
            ),
        )

    # Roh-Kandidaten bestimmen
    buildup_raw, drop_raw = _detect_buildup_and_drop(sub_bars, mh_bars, bpm_conf)

    # Confidence-Gate für Build-up & Drop (bei flachen/unsicheren Tracks greift der Fallback)
    valid_drop = drop_raw if (drop_raw is not None and drop_raw[1] >= cfg.min_confidence) else None
    valid_buildup = (
        buildup_raw
        if (
            valid_drop is not None
            and buildup_raw is not None
            and buildup_raw[1] >= cfg.min_confidence
        )
        else None
    )

    fallback_used = valid_drop is None
    outro_raw = _detect_outro(
        sub_bars,
        drop_bar=valid_drop[0] if valid_drop is not None else None,
        quantize_bars=cfg.quantize_bars,
        bpm_confidence=bpm_conf,
    )

    # Quantisierung aller erkannten Zeitpunkte auf das 4- oder 8-Bar-Raster
    cues_list: list[CuePoint] = []
    step_bars = cfg.quantize_bars

    # 1. Intro (Bar 0 am Beatgrid-Anker)
    intro_raw_s = round(grid_anchor_s, 3)
    intro_s, intro_bar = quantize_to_bar_grid(
        intro_raw_s,
        grid_anchor_s,
        bpm,
        quantize_bars=step_bars,
        beats_per_bar=cfg.beats_per_bar,
        duration_s=duration_s,
    )
    intro_conf = round(min(1.0, 0.55 + 0.45 * bpm_conf), 3)
    cues_list.append(
        CuePoint(
            kind="intro",
            label=SECTION_LABELS["intro"],
            start_s=intro_s,
            raw_start_s=intro_raw_s,
            bar_index=intro_bar,
            confidence=intro_conf,
        )
    )

    # 2. Drop & Build-up (mit Kollisionsschutz nach Quantisierung)
    drop_q_bar: int | None = None
    if valid_drop is not None:
        d_raw_s = round(grid_anchor_s + valid_drop[0] * bar_s, 3)
        d_s, d_bar = quantize_to_bar_grid(
            d_raw_s,
            grid_anchor_s,
            bpm,
            quantize_bars=step_bars,
            beats_per_bar=cfg.beats_per_bar,
            duration_s=duration_s,
        )
        if d_bar <= intro_bar and grid_anchor_s + (intro_bar + step_bars) * bar_s < duration_s:
            d_bar = intro_bar + step_bars
            d_s = round(grid_anchor_s + d_bar * bar_s, 3)

        if d_bar > intro_bar:
            drop_q_bar = d_bar
            if valid_buildup is not None:
                b_raw_s = round(grid_anchor_s + valid_buildup[0] * bar_s, 3)
                b_s, b_bar = quantize_to_bar_grid(
                    b_raw_s,
                    grid_anchor_s,
                    bpm,
                    quantize_bars=step_bars,
                    beats_per_bar=cfg.beats_per_bar,
                    duration_s=duration_s,
                )
                # Build-up darf durch grobe Quantisierung nicht auf denselben Takt wie Drop fallen
                if b_bar >= d_bar:
                    b_bar = d_bar - step_bars
                    b_s = round(grid_anchor_s + b_bar * bar_s, 3)
                if b_bar > intro_bar and b_bar < d_bar:
                    cues_list.append(
                        CuePoint(
                            kind="buildup",
                            label=SECTION_LABELS["buildup"],
                            start_s=b_s,
                            raw_start_s=b_raw_s,
                            bar_index=b_bar,
                            confidence=valid_buildup[1],
                        )
                    )
            cues_list.append(
                CuePoint(
                    kind="drop",
                    label=SECTION_LABELS["drop"],
                    start_s=d_s,
                    raw_start_s=d_raw_s,
                    bar_index=d_bar,
                    confidence=valid_drop[1],
                )
            )
        else:
            fallback_used = True

    # 3. Outro (strikt hinter allen bisherigen Cues)
    if outro_raw is not None:
        last_bar = cues_list[-1].bar_index
        o_raw_s = round(grid_anchor_s + outro_raw[0] * bar_s, 3)
        o_s, o_bar = quantize_to_bar_grid(
            o_raw_s,
            grid_anchor_s,
            bpm,
            quantize_bars=step_bars,
            beats_per_bar=cfg.beats_per_bar,
            duration_s=duration_s,
        )
        if o_bar <= last_bar:
            candidate_bar = last_bar + step_bars
            candidate_s = grid_anchor_s + candidate_bar * bar_s
            if candidate_s < duration_s:
                o_bar = candidate_bar
                o_s = round(candidate_s, 3)
        if o_bar > last_bar and o_s < duration_s:
            cues_list.append(
                CuePoint(
                    kind="outro",
                    label=SECTION_LABELS["outro"],
                    start_s=o_s,
                    raw_start_s=o_raw_s,
                    bar_index=o_bar,
                    confidence=outro_raw[1],
                )
            )

    # Gesamt-Konfidenz
    if fallback_used:
        # Bei flachem Track bewusst gedeckelt, damit der Aufrufer den Fallback klar erkennt
        overall_conf = round(min(cfg.min_confidence - 0.05, max(0.2, bpm_conf * 0.55)), 3)
        overall_conf = max(0.0, overall_conf)
    else:
        sec_confs = [c.confidence for c in cues_list]
        overall_conf = round(
            min(1.0, 0.70 * (sum(sec_confs) / len(sec_confs)) + 0.30 * bpm_conf),
            3,
        )

    return CueAnalysisResult(
        bpm=bpm,
        bpm_confidence=bpm_conf,
        bpm_octave_corrected=octave_corrected,
        grid_anchor_s=grid_anchor_s,
        duration_s=round(duration_s, 3),
        overall_confidence=overall_conf,
        fallback_used=fallback_used,
        cues=tuple(cues_list),
    )


def analyze_audio_file(
    path: Path | str,
    *,
    config: CueAnalyzerConfig | None = None,
) -> CueAnalysisResult:
    """Dekodiert eine Audiodatei und führt die automatische Cue-Erkennung aus. Wirft nie."""
    audio_path = Path(path)
    try:
        audio = _decode_audio(audio_path, sr=ANALYSIS_SR)
        if audio is None:
            return _empty_result(0.0)
        return analyze_audio_array(audio, ANALYSIS_SR, config=config)
    except Exception as exc:  # noqa: BLE001
        log.warning("Cue-Analyse fehlgeschlagen für %s: %s", audio_path, exc)
        return _empty_result(0.0)


def main(argv: list[str] | None = None) -> int:
    """CLI: ``python -m sc_digger.cue_analyzer <audio_datei> [Optionen]``."""
    parser = argparse.ArgumentParser(
        prog="python -m sc_digger.cue_analyzer",
        description="Automatische Cue-Erkennung für Schranz / Hard Techno (148–170 BPM).",
    )
    parser.add_argument("audio", help="Pfad zur Audiodatei")
    parser.add_argument("--config", default=None, help="Optionale config.yaml für Defaults")
    parser.add_argument("--bpm-min", type=float, default=None, help="Minimale BPM (Standard 148)")
    parser.add_argument("--bpm-max", type=float, default=None, help="Maximale BPM (Standard 170)")
    parser.add_argument(
        "--quantize-bars",
        type=int,
        choices=(4, 8),
        default=None,
        help="Quantisierungsraster in Takten (4 oder 8)",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=None,
        help="Mindest-Konfidenz für Build-up/Drop (0.0–1.0)",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="Ausgabe als JSON")
    args = parser.parse_args(argv)

    target = Path(args.audio)
    if not target.is_file():
        print(f"Datei nicht gefunden: {target}", file=sys.stderr)
        return 1

    base_cfg = CueAnalyzerConfig()
    if args.config:
        from sc_digger.models import Config

        base_cfg = CueAnalyzerConfig.from_config(Config.load(args.config))

    cfg = CueAnalyzerConfig(
        bpm_min=args.bpm_min if args.bpm_min is not None else base_cfg.bpm_min,
        bpm_max=args.bpm_max if args.bpm_max is not None else base_cfg.bpm_max,
        quantize_bars=args.quantize_bars if args.quantize_bars is not None else base_cfg.quantize_bars,
        min_confidence=args.min_confidence if args.min_confidence is not None else base_cfg.min_confidence,
    )
    result = analyze_audio_file(target, config=cfg)

    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 0

    bpm_str = f"{result.bpm:.1f}" if result.bpm is not None else "unbekannt"
    oct_note = " (Oktave korrigiert)" if result.bpm_octave_corrected else ""
    fb_note = " [Fallback]" if result.fallback_used else ""
    print(
        f"BPM: {bpm_str}{oct_note} | Anker: {result.grid_anchor_s:.3f} s | "
        f"Konfidenz: {result.overall_confidence:.2f}{fb_note}"
    )
    for cue in result.cues:
        print(
            f"  {cue.label:<10} {cue.start_s:7.3f} s  "
            f"(Bar {cue.bar_index:3d}, roh {cue.raw_start_s:7.3f} s, conf {cue.confidence:.2f})"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
