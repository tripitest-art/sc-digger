"""Leichtgewichtige Waveform-Peaks für den Sticky-Audio-Player (Triage Slice 2).

Berechnet einmalig normalisierte Amplituden-Peaks (0.0..1.0) per ``ffmpeg`` (8 kHz mono PCM)
und ``numpy``, rein lesend (Goldene Regel 4) und cached das Ergebnis als kompaktes JSON
neben der State-DB (``waveform_cache/``). Schlägt ``ffmpeg`` fehl oder fehlt die Datei,
kommt ``None`` zurück – der Player fällt dann nahtlos auf den einfachen Scrubber zurück.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

import numpy as np

log = logging.getLogger(__name__)

DEFAULT_BINS = 150
MIN_BINS = 32
MAX_BINS = 400
SAMPLE_RATE_HZ = 8000
FFMPEG_TIMEOUT_S = 15
CACHE_DIR_NAME = "waveform_cache"
DEFAULT_MAX_CACHE_FILES = 2000


def clamp_bins(raw_bins: int | None) -> int:
    """Begrenzt die gewünschte Balkenanzahl auf [MIN_BINS, MAX_BINS]."""
    if raw_bins is None:
        return DEFAULT_BINS
    return max(MIN_BINS, min(int(raw_bins), MAX_BINS))


def cache_dir_for(state_db_path: str | Path) -> Path:
    """``<Ordner von state_db_path>/waveform_cache``."""
    return Path(state_db_path).parent / CACHE_DIR_NAME


def compute_waveform_peaks(
    audio_path: str | Path,
    *,
    bins: int = DEFAULT_BINS,
    timeout_s: int = FFMPEG_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Dekodiert ``audio_path`` rein lesend per ffmpeg zu 8 kHz Mono-PCM und liefert Peak-Balken.

    Rückgabe: ``{"peaks": list[float], "bins": int, "duration_s": float}`` oder ``None``
    bei fehlender Datei, ffmpeg-Fehler oder leerem Stream. Wirft nie.
    """
    path = Path(audio_path)
    if not path.is_file():
        return None
    n_bins = clamp_bins(bins)

    cmd = [
        "ffmpeg",
        "-v", "error",
        "-nostdin",
        "-i", str(path),
        "-ac", "1",
        "-ar", str(SAMPLE_RATE_HZ),
        "-f", "s16le",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("Waveform-Extraktion fehlgeschlagen (%s): %s", path.name, exc)
        return None

    if proc.returncode != 0 or not proc.stdout:
        return None

    # Auf gerade Bytezahl kürzen, damit np.frombuffer(int16) nie an einem unvollständigen Sample scheitert.
    raw = proc.stdout
    usable_len = len(raw) - (len(raw) % 2)
    if usable_len < 2:
        return None

    samples = np.frombuffer(raw[:usable_len], dtype=np.int16)
    n_samples = int(samples.size)
    if n_samples == 0:
        return None

    duration_s = round(n_samples / float(SAMPLE_RATE_HZ), 2)
    abs_samples = np.abs(samples.astype(np.int32))

    # Gleichmäßige Aufteilung in n_bins Segmente (bei sehr kurzen Clips weniger Bins möglich).
    effective_bins = min(n_bins, n_samples)
    edges = np.linspace(0, n_samples, effective_bins + 1, dtype=np.int64)
    raw_peaks = np.array(
        [int(abs_samples[edges[i]:edges[i + 1]].max()) for i in range(effective_bins)],
        dtype=np.float64,
    )
    max_val = float(raw_peaks.max()) if raw_peaks.size else 0.0
    if max_val > 0.0:
        norm = raw_peaks / max_val
    else:
        norm = np.zeros_like(raw_peaks)

    peaks = [round(float(v), 3) for v in norm]
    return {
        "peaks": peaks,
        "bins": len(peaks),
        "duration_s": duration_s,
    }


def _prune_cache(cache_dir: Path, max_files: int) -> None:
    """Entfernt die ältesten Cache-Dateien, sobald ``max_files`` überschritten ist."""
    try:
        files = sorted(
            (p for p in cache_dir.glob("*.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
        excess = len(files) - max(1, int(max_files))
        for old in files[: max(0, excess)]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _read_cached(cache_file: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(data, dict)
        and isinstance(data.get("peaks"), list)
        and isinstance(data.get("bins"), int)
    ):
        return data
    return None


def _write_cached(cache_file: Path, payload: dict[str, Any]) -> None:
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_name(cache_file.name + ".tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cache_file)
    except OSError as exc:
        log.debug("Waveform-Cache nicht geschrieben: %s", exc)


def get_or_build_waveform(
    audio_path: str | Path,
    cache_dir: str | Path,
    track_id: int,
    *,
    bins: int = DEFAULT_BINS,
    max_cache_files: int = DEFAULT_MAX_CACHE_FILES,
) -> dict[str, Any] | None:
    """Liest Waveform-Peaks aus dem Cache oder berechnet sie einmalig neu.

    Der Dateiname enthält ``track_id``, ``mtime_ms`` und ``bins``; ändert sich die Datei,
    entsteht automatisch ein neuer Eintrag. Wirft nie.
    """
    path = Path(audio_path)
    try:
        stat = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None

    n_bins = clamp_bins(bins)
    mtime_ms = int(stat.st_mtime * 1000)
    cdir = Path(cache_dir)
    cache_file = cdir / f"{int(track_id)}_{mtime_ms}_{n_bins}.json"

    cached = _read_cached(cache_file)
    if cached is not None:
        return cached

    computed = compute_waveform_peaks(path, bins=n_bins)
    if computed is None:
        return None

    _write_cached(cache_file, computed)
    _prune_cache(cdir, max_cache_files)
    return computed
