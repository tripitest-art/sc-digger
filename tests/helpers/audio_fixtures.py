"""Deterministische Audio-Test-Fixtures ohne Netzwerk und ohne Binärdateien im Repo.

Synthetisiert Test-Signale über NumPy und lokales ``ffmpeg`` in den übergebenen Pfad.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

import numpy as np


def _ffmpeg_run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, capture_output=True)


def _write_wav_f32_to_pcm(path: Path, samples: np.ndarray, sr: int, codec: str) -> Path:
    """Schreibt Stereo-Float32-Samples über ffmpeg in das gewünschte Zielformat."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if samples.ndim == 1:
        stereo = np.column_stack([samples, samples])
    else:
        stereo = samples
    pcm = np.clip(stereo, -1.0, 1.0).astype("<f4")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".raw")
    os.close(fd)
    tmp_raw = Path(tmp_name)
    try:
        tmp_raw.write_bytes(pcm.tobytes())
        _ffmpeg_run([
            "ffmpeg", "-y", "-v", "error",
            "-f", "f32le", "-ar", str(sr), "-ac", "2", "-i", str(tmp_raw),
            "-c:a", codec, str(path),
        ])
    finally:
        tmp_raw.unlink(missing_ok=True)
    return path


def make_schranz_wav(
    path: Path,
    *,
    bpm: float = 156.0,
    sr: int = 44100,
    bits: int = 24,
    intro_s: float = 4.0,
    main1_s: float = 8.0,
    break_s: float = 6.0,
    main2_s: float = 8.0,
    outro_s: float = 4.0,
    amp: float = 0.4,
) -> Path:
    """Erzeugt ein deterministisches Techno-Signal mit 40–120-Hz-Kicks + Breitband-Hi-Hat.

    Struktur: Intro (leise), Main 1 (Kicks + Hi-Hats), Break (ohne Kicks), Main 2, Outro.
    """
    codec_map = {16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_f32le"}
    if bits not in codec_map:
        raise ValueError(f"Nicht unterstützte Bittiefe: {bits}")
    codec = codec_map[bits]

    rng = np.random.default_rng(42)
    total_s = intro_s + main1_s + break_s + main2_s + outro_s
    n_total = int(round(total_s * sr))
    sig = np.zeros(n_total, dtype=np.float64)

    beat_s = 60.0 / bpm
    kick_len = int(0.18 * sr)
    t_kick = np.arange(kick_len, dtype=np.float64) / sr
    # Frequenz-Sweep von 120 Hz auf 45 Hz für druckvollen Kick
    kick_freq = 45.0 + 75.0 * np.exp(-t_kick / 0.045)
    kick_phase = 2.0 * np.pi * np.cumsum(kick_freq) / sr
    kick_env = np.exp(-t_kick / 0.07)
    kick_wave = np.sin(kick_phase) * kick_env

    # Offbeat-Hi-Hat (breitbandiges Rauschen bis Nyquist > 20 kHz)
    hat_len = int(0.05 * sr)
    hat_env = np.exp(-np.arange(hat_len, dtype=np.float64) / (0.015 * sr))
    hat_noise = rng.standard_normal(hat_len) * hat_env * 0.28

    def _add_segment(start_s: float, dur_s: float, *, with_kick: bool, gain: float) -> None:
        start_idx = int(round(start_s * sr))
        end_idx = min(n_total, start_idx + int(round(dur_s * sr)))
        seg_n = end_idx - start_idx
        if seg_n <= 0:
            return
        # Leises Grundrauschen für durchgehende spektrale Abdeckung > 20 kHz
        sig[start_idx:end_idx] += rng.standard_normal(seg_n) * (amp * 0.08 * gain)
        t_pos = 0.0
        while t_pos < dur_s:
            idx = start_idx + int(round(t_pos * sr))
            if with_kick and idx < end_idx:
                avail = min(kick_len, end_idx - idx)
                sig[idx:idx + avail] += kick_wave[:avail] * (amp * gain)
            hat_idx = idx + int(round(0.5 * beat_s * sr))
            if hat_idx < end_idx:
                avail_h = min(hat_len, end_idx - hat_idx)
                sig[hat_idx:hat_idx + avail_h] += hat_noise[:avail_h] * (amp * gain)
            t_pos += beat_s

    cur = 0.0
    _add_segment(cur, intro_s, with_kick=False, gain=0.4)
    cur += intro_s
    _add_segment(cur, main1_s, with_kick=True, gain=1.0)
    cur += main1_s
    _add_segment(cur, break_s, with_kick=False, gain=0.35)
    cur += break_s
    _add_segment(cur, main2_s, with_kick=True, gain=1.0)
    cur += main2_s
    _add_segment(cur, outro_s, with_kick=False, gain=0.4)

    return _write_wav_f32_to_pcm(path, sig, sr, codec)


def make_white_noise(
    path: Path,
    *,
    duration_s: float = 6.0,
    sr: int = 44100,
    codec: str = "pcm_s16le",
    extra_args: Sequence[str] = (),
) -> Path:
    """Erzeugt deterministisches weißes Rauschen über ffmpeg."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", f"anoisesrc=c=white:r={sr}:a=0.3:s=1:d={duration_s}",
        "-ac", "2", "-ar", str(sr),
        "-c:a", codec, *extra_args, str(path),
    ]
    _ffmpeg_run(cmd)
    return path


def make_transcode_mp3(
    path: Path,
    *,
    src_kbps: int = 128,
    dst_kbps: int = 320,
    duration_s: float = 6.0,
) -> Path:
    """Erzeugt einen typischen Fake-Transcode (z. B. 128k MP3 nach 320k MP3)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        src_mp3 = Path(tmp) / "src.mp3"
        _ffmpeg_run([
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"anoisesrc=c=white:r=44100:a=0.3:s=1:d={duration_s}",
            "-ac", "2", "-ar", "44100",
            "-c:a", "libmp3lame", "-b:a", f"{src_kbps}k", str(src_mp3),
        ])
        _ffmpeg_run([
            "ffmpeg", "-y", "-v", "error", "-i", str(src_mp3),
            "-c:a", "libmp3lame", "-b:a", f"{dst_kbps}k", str(path),
        ])
    return path


def make_hf_spike_fake_wav(
    path: Path,
    *,
    duration_s: float = 6.0,
    sr: int = 44100,
    cutoff_hz: float = 15500.0,
    spike_hz: float = 20500.0,
    spike_amp: float = 0.02,
) -> Path:
    """Tiefpassgefiltertes Rauschen (Cutoff ``cutoff_hz``) plus schmaler Einzel-Sinus-Spike."""
    n = int(round(duration_s * sr))
    rng = np.random.default_rng(123)
    noise = rng.standard_normal(n)

    # Idealer Frequenzbereichs-Tiefpass auf dem deterministischen Rauschen
    spec = np.fft.rfft(noise)
    freqs = np.fft.rfftfreq(n, 1.0 / sr)
    spec[freqs > cutoff_hz] = 0.0
    filtered = np.fft.irfft(spec, n=n)
    max_val = float(np.max(np.abs(filtered))) or 1.0
    filtered = filtered / max_val * 0.35

    t = np.arange(n, dtype=np.float64) / sr
    spike = spike_amp * np.sin(2.0 * np.pi * spike_hz * t)
    return _write_wav_f32_to_pcm(path, filtered + spike, sr, "pcm_s16le")


def make_vbr_mp3(
    path: Path,
    *,
    quality: int = 0,
    duration_s: float = 8.0,
) -> Path:
    """Erzeugt eine LAME-VBR-MP3-Datei (``-q:a <quality>``)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg_run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", f"anoisesrc=c=pink:r=44100:a=0.3:s=1:d={duration_s}",
        "-ac", "2", "-ar", "44100",
        "-c:a", "libmp3lame", "-q:a", str(quality), str(path),
    ])
    return path


def make_corrupt_file(path: Path, *, mode: str = "truncated_mp3") -> Path:
    """Erzeugt deterministisch defekte Audio-Testdateien.

    Unterstützte Modi:
    - ``"zero_bytes"``: leere Datei (0 Byte)
    - ``"bad_header_wav"``: ungültige Header-Bytes mit ``.wav``-Endung
    - ``"truncated_mp3"``: gültige 320k-MP3-Datei, deren letzte 40 % abgeschnitten
      und mit defektem Frame-Müll korrumpiert sind, sodass ``ffprobe`` den Header
      noch liest, ``ffmpeg`` beim vollständigen Stream-Decode aber Fehler meldet.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "zero_bytes":
        path.write_bytes(b"")
        return path
    if mode == "bad_header_wav":
        path.write_bytes(b"NOT_A_RIFF_HEADER" + b"\x00\xff\x13\x37" * 256)
        return path
    if mode == "truncated_mp3":
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            clean = Path(tmp) / "clean.mp3"
            make_white_noise(clean, duration_s=10.0, codec="libmp3lame", extra_args=("-b:a", "320k"))
            data = clean.read_bytes()
        keep = int(len(data) * 0.8)
        # Defekter MP3-Sync-Header (0xFF 0xFB) mit ungültigen Frame-Daten am Dateiende
        corrupt_tail = (b"\xff\xfb\x90\x00" + b"\x55\xaa\x00\xff" * 64) * 4
        path.write_bytes(data[:keep] + corrupt_tail)
        return path
    raise ValueError(f"Unbekannter Corrupt-Modus: {mode!r}")
