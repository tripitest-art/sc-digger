"""Audio-Qualitätsprüfung: Container/Bitrate per ffprobe, Fake-Erkennung per Spektrum,
Lautheit/Clipping per EBU R128.

Bitrate allein täuscht: Ein 128-kbps-MP3, das nach 320 kbps oder WAV konvertiert wurde,
hat trotzdem eine harte Frequenzgrenze bei ~16 kHz. Das lässt sich im Spektrum sehen.

Separat davon: viele Hard-Techno-Free-DLs sind brickwall-gemastert (kein Headroom mehr,
Dauer-Clipping). Das ist ein Mastering-Problem, kein Fake-Problem, deshalb ein eigenes
Flag ("clipped") statt es mit "ok" zu vermischen.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path

import numpy as np

from .models import Config

log = logging.getLogger(__name__)

_LUFS_RE = re.compile(r"^\s*I:\s*([+-]?\d+(?:\.\d+)?)\s*LUFS", re.M)
_PEAK_RE = re.compile(r"^\s*Peak:\s*([+-]?\d+(?:\.\d+)?)\s*dBFS", re.M)
_LRA_RE = re.compile(r"^\s*LRA:\s*([+-]?\d+(?:\.\d+)?)\s*LU\b", re.M)


# Eingaben nur aus Datei oder Pipe: eine hochgeladene Datei, die ffmpeg am Inhalt als Playlist
# (HLS, concat) erkennt, darf keine weiteren Ressourcen (http, tcp, andere Pfade per Protokoll) laden.
# Muss vor jedem ``-i`` stehen (Eingabe-Option).
LOCAL_ONLY = ("-protocol_whitelist", "file,pipe")


def _local_path(path: Path | str) -> str:
    """Absoluter Dateipfad für ffmpeg/ffprobe: verhindert, dass relative Namen mit ':' als
    Protokoll (blockiert durch LOCAL_ONLY) oder führendem '-' als Option geparst werden."""
    return os.path.abspath(os.fspath(path))


def _safe_int(*values: object) -> int:
    """Erster parsebarer, endlicher Ganzzahl-Wert aus values, sonst 0 (fängt z. B. 'N/A' ab)."""
    for val in values:
        if val is None or isinstance(val, bool):
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num):
            return int(num)
    return 0


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout)


def probe(path: Path) -> dict:
    r = _run([
        "ffprobe", "-v", "error", *LOCAL_ONLY, "-select_streams", "a:0",
        "-show_entries", "stream=codec_name,sample_fmt,sample_rate,channels,bit_rate,bits_per_raw_sample",
        "-show_entries", "format=format_name,duration,bit_rate",
        "-of", "json", _local_path(path),
    ])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode(errors="replace"))
    try:
        data = json.loads(r.stdout)
    except (ValueError, TypeError) as e:
        raise RuntimeError(f"Ungültige ffprobe-JSON-Ausgabe für {path}: {e}") from e
    if not isinstance(data, dict):
        raise RuntimeError(f"Unerwartete ffprobe-JSON-Struktur für {path}: {type(data).__name__}")
    return data


# 32/64-Bit-Formate, die Rekordbox und CDJs ablehnen ("Ungültiges Dateiformat").
# Float-WAVs entstehen bei Free-DLs regelmäßig, wenn das Mastering-Tool in 32-Bit-Float
# exportiert; das Material selbst ist nicht besser als 24-Bit-PCM.
_32BIT_CODECS = {
    "pcm_f32le", "pcm_f32be", "pcm_f64le", "pcm_f64be",
    "pcm_s32le", "pcm_s32be",
}
# Dieselben Formate, wie ffprobe sie im Feld sample_fmt meldet (flt/dbl = Float, s32 = Int).
_32BIT_SAMPLE_FMTS = {"flt", "fltp", "dbl", "dblp", "s32", "s32p"}


def _is_32bit_stream(stream: dict) -> bool:
    """Prüft ein einzelnes ffprobe-Stream-Dict auf 32/64-Bit-Audio oder Float-Samples."""
    codec = (stream.get("codec_name") or "").lower()
    sample_fmt = (stream.get("sample_fmt") or "").lower()
    if codec in _32BIT_CODECS:
        return True
    # 16/24-Bit-PCM deklariert ffmpeg intern als sample_fmt s32 (Sample-Breite im
    # Decoder). Ohne diese Ausnahme gälte jedes konvertierte 24-Bit-WAV als 32-Bit.
    if codec.startswith(("pcm_s16", "pcm_s24", "pcm_s8", "pcm_u8")):
        return False
    if sample_fmt in _32BIT_SAMPLE_FMTS:
        return True
    try:
        return int(stream.get("bits_per_raw_sample")) == 32
    except (TypeError, ValueError):
        return False


def is_32bit_or_float(path: Path, *, probe_info: dict | None = None) -> bool:
    """True, wenn die Datei 32/64-Bit-Audio oder Float-Samples enthält.

    Geprüft werden Codec (pcm_f32le, pcm_s32le, …), sample_fmt (flt, dbl, s32, …) und
    bits_per_raw_sample == 32. Ausnahme: ffprobe meldet für pcm_s16*/pcm_s24* ebenfalls
    sample_fmt s32 (Decoder-Sample-Breite); solche Dateien gelten als nicht 32-Bit.
    Wird ein bereits geladenes ``probe_info`` aus ``probe()`` übergeben, entfällt der
    zweite ``ffprobe``-Subprozess.
    Wirft nie: fehlende oder kaputte Dateien -> False.
    """
    try:
        if probe_info is not None:
            streams = probe_info.get("streams") or []
            return _is_32bit_stream(streams[0]) if streams else False
        r = _run([
            "ffprobe", "-v", "error", *LOCAL_ONLY, "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,sample_fmt,bits_per_raw_sample",
            "-of", "json", _local_path(path),
        ])
        if r.returncode != 0:
            return False
        streams = json.loads(r.stdout).get("streams") or []
        if not streams:
            return False
        return _is_32bit_stream(streams[0])
    except Exception:
        return False


def convert_to_pcm24(path: Path) -> bool:
    """Konvertiert WAV/AIFF in 24-Bit-PCM (WAV: little, AIFF: big endian), atomar.

    Rekordbox/CDJs lesen nur PCM bis 24 Bit. Der Container bleibt gleich (Endung
    entscheidet), Metadaten werden mitgenommen (-map_metadata 0), die Dateirechte
    ebenfalls. Geschrieben wird in eine Temp-Datei im selben Verzeichnis, dann
    os.replace — ein Abbruch hinterlässt nie eine halbe Datei. True bei Erfolg,
    False bei jedem Fehler. Wirft nie.
    """
    try:
        path = Path(path)
        suffix = path.suffix.lower()
        if suffix not in (".wav", ".aif", ".aiff"):
            return False
        codec = "pcm_s24be" if suffix in (".aif", ".aiff") else "pcm_s24le"

        # Endung muss erhalten bleiben: ffmpeg wählt den Container am Dateinamen.
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.stem}-pcm24-", suffix=path.suffix,
        )
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
            r = _run([
                "ffmpeg", "-v", "error", "-y", *LOCAL_ONLY, "-i", str(path),
                "-map_metadata", "0", "-c:a", codec, str(tmp),
            ], timeout=600)
            if r.returncode != 0:
                log.warning(
                    "Konvertierung nach 24 Bit fehlgeschlagen für %s: %s",
                    path.name, r.stderr.decode(errors="replace").strip(),
                )
                return False
            os.chmod(tmp, mode)
            os.replace(tmp, path)
            return True
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    except Exception as e:
        log.warning("Konvertierung nach 24 Bit fehlgeschlagen für %s: %s", path, e)
        return False


def convert_wav_to_flac(path: Path) -> Path | None:
    """Wandelt eine WAV-Datei verlustfrei in FLAC um (Compression-Level 8), atomar.

    WAV kann keine brauchbaren Tags tragen; FLAC ist rund halb so groß und taggbar.
    Geschrieben wird in eine Temp-Datei im selben Ordner; erst wenn ffmpeg sauber
    durchlief und die Dauer der FLAC-Datei zur WAV passt (±0,1 s), wird sie unter
    `<name>.flac` abgelegt und die WAV gelöscht. Existiert `<name>.flac` schon, wird
    nichts überschrieben. Rückgabe: Pfad der FLAC-Datei oder None bei jedem Fehler
    (dann bleibt die WAV unverändert liegen). Wirft nie.
    """
    tmp: Path | None = None
    try:
        path = Path(path)
        if path.suffix.lower() != ".wav":
            return None
        target = path.with_suffix(".flac")
        if target.exists():
            log.warning("FLAC-Ziel existiert bereits, WAV bleibt: %s", target.name)
            return None

        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-flac-", suffix=".flac")
        os.close(fd)
        tmp = Path(tmp_name)
        r = _run([
            "ffmpeg", "-v", "error", "-y", *LOCAL_ONLY, "-i", str(path),
            "-map_metadata", "0", "-c:a", "flac", "-compression_level", "8", str(tmp),
        ], timeout=600)
        if r.returncode != 0:
            log.warning("FLAC-Konvertierung fehlgeschlagen für %s: %s",
                        path.name, r.stderr.decode(errors="replace").strip())
            return None
        src_s = float(probe(path).get("format", {}).get("duration") or 0)
        dst_s = float(probe(tmp).get("format", {}).get("duration") or 0)
        if src_s <= 0 or abs(src_s - dst_s) > 0.1:
            log.warning("FLAC-Konvertierung für %s verworfen: Dauer %.2f s statt %.2f s",
                        path.name, dst_s, src_s)
            return None
        os.chmod(tmp, stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, target)
        tmp = None
        try:
            path.unlink()
        except OSError as e:
            log.warning("WAV nach FLAC-Konvertierung nicht gelöscht (%s): %s", path.name, e)
        return target
    except Exception as e:
        log.warning("FLAC-Konvertierung fehlgeschlagen für %s: %s", path, e)
        return None
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


# Abtastrate, auf die für die Spektrumsmessung dekodiert wird (Nyquist = 22,05 kHz).
_SR = 44100
# Maximalamplitude (Vollaussteuerung = 1.0), unter der nichts Messbares mehr liegt (≈ -80 dBFS).
# Ein 16-Bit-Rauschen von ±1 LSB (≈ 3e-5) fällt ebenfalls darunter. Stille würde sonst
# im Spektrum nur Rauschboden vergleichen und fälschlich "volle Bandbreite" melden.
_SILENCE_PEAK = 1e-4
# Ab dieser Dauer misst check_file an zwei Stellen statt an einer (siehe _cutoff_offsets).
_MULTI_WINDOW_MIN_S = 150

# Verlustfreie Codecs neben allen PCM-Varianten (pcm_s16le, pcm_s24le, pcm_s32le, pcm_f32le,
# pcm_s16be, …). Die Dateiendung allein sagt nichts: ein AAC-Stream kann in .wav stecken.
_LOSSLESS_CODECS = ("flac", "alac", "wavpack", "ape", "tta")


def is_lossless_codec(codec: str) -> bool:
    """True für verlustfreie Codecs: alle PCM-Formate sowie FLAC, ALAC, WavPack, APE, TTA."""
    codec = codec or ""
    return codec.startswith("pcm_") or codec in _LOSSLESS_CODECS


def _decode_window(path: Path, seconds: int, offset: int | None) -> np.ndarray:
    """Dekodiert einen Ausschnitt als Mono-float32 bei 44,1 kHz. offset=None: ab Dateianfang."""
    cmd = ["ffmpeg", "-v", "error", *LOCAL_ONLY]
    if offset is not None:
        cmd += ["-ss", str(offset)]
    cmd += ["-t", str(seconds), "-i", _local_path(path), "-ac", "1", "-ar", str(_SR), "-f", "f32le", "-"]
    try:
        r = _run(cmd, timeout=180)
    except (subprocess.SubprocessError, OSError) as e:
        log.warning("ffmpeg-Dekodierung fehlgeschlagen für %s: %s", path.name, e)
        return np.array([], dtype=np.float32)
    if r.returncode != 0:
        err = (r.stderr or b"").decode(errors="replace").strip()[:300]
        log.warning("ffmpeg-Dekodierung fehlgeschlagen für %s (Exit-Code %d): %s",
                    path.name, r.returncode, err)
        return np.array([], dtype=np.float32)
    raw = r.stdout or b""
    # Abgeschnittene Streams liefern teils keine 4-Byte-Vielfachen; Überhang verwerfen statt ValueError.
    usable = len(raw) - (len(raw) % 4)
    if usable <= 0:
        return np.array([], dtype=np.float32)
    return np.frombuffer(raw[:usable], dtype=np.float32)


def _window_cutoff_hz(audio: np.ndarray, *, min_consecutive_bins: int = 4) -> float:
    """Obere Frequenzgrenze eines dekodierten Ausschnitts; 0.0 bei Stille/nicht messbar.

    ``min_consecutive_bins`` verlangt so viele aufeinanderfolgende FFT-Bins über der
    Schwelle, damit einzelne schmale Stör-Spikes (z. B. bei 20,5 kHz) das Gate nicht
    aushebeln.
    """
    n_fft = 4096
    if audio.size < n_fft or not np.all(np.isfinite(audio)):
        return 0.0
    if not float(np.max(np.abs(audio))) >= _SILENCE_PEAK:
        return 0.0

    hop = n_fft // 2
    window = np.hanning(n_fft)
    frames = [
        np.abs(np.fft.rfft(audio[i:i + n_fft] * window))
        for i in range(0, audio.size - n_fft + 1, hop)
    ]
    spec = 20 * np.log10(np.mean(frames, axis=0) + 1e-12)
    freqs = np.fft.rfftfreq(n_fft, 1 / _SR)

    # Referenzpegel: Median im Musikband 1-8 kHz. Cutoff = letzte Frequenz,
    # die noch innerhalb von 60 dB unter dieser Referenz liegt.
    ref = np.median(spec[(freqs > 1000) & (freqs < 8000)])
    above = spec > ref - 60
    if min_consecutive_bins <= 1:
        active = np.where(above)[0]
        return float(freqs[active[-1]]) if active.size else 0.0
    if above.size < min_consecutive_bins:
        return 0.0
    runs = np.convolve(
        above.astype(np.int8),
        np.ones(min_consecutive_bins, dtype=np.int8),
        mode="valid",
    )
    hits = np.where(runs == min_consecutive_bins)[0]
    if not hits.size:
        return 0.0
    return float(freqs[hits[-1] + min_consecutive_bins - 1])


def spectral_cutoff_hz(
    path: Path,
    seconds: int = 30,
    offset: int = 60,
    offsets: tuple[int, ...] | list[int] | None = None,
    min_consecutive_bins: int = 4,
) -> float:
    """Schätzt die obere Frequenzgrenze des Materials.

    Dekodiert einen Ausschnitt aus dem Trackinneren (offset), mittelt das Spektrum
    und sucht die höchste Frequenz, die noch deutlich über dem Rauschboden liegt.

    Wird `offsets` übergeben (z. B. (30, 75)), wird an allen angegebenen Offsets gemessen
    und das Maximum zurückgegeben. Das schützt vor langen, leisen Intros: Ein Fake ist
    überall abgeschnitten, ein echter Track zeigt seine Bandbreite spätestens im lauten Teil.
    Liegt keine Messung über 0.0, wird 0.0 zurückgegeben. Reine Stille liefert 0.0.

    Ein Fenster, das hinter dem Dateiende liegt (zu wenig Audio), zählt nicht. Hat gar kein
    Fenster genug Audio, wird vom Dateianfang gemessen (kurze Dateien).
    """
    # Mindestlänge je Fenster: 5 s bzw. 3 s ab Dateianfang; bei kurzen Fenstern (seconds < 5)
    # entsprechend weniger, sonst könnte ein 2-s-Fenster nie als gültig durchgehen.
    min_window = int(min(5.0, 0.9 * seconds) * _SR)
    min_start = int(min(3.0, 0.9 * seconds) * _SR)

    windows = list(dict.fromkeys(max(0, int(o)) for o in offsets)) if offsets else [offset]
    cutoffs: list[float] = []
    for off in windows:
        audio = _decode_window(path, seconds, off)
        if audio.size >= min_window:
            cutoffs.append(_window_cutoff_hz(audio, min_consecutive_bins=min_consecutive_bins))
    if not cutoffs:
        # Track kürzer als alle Offsets -> vom Anfang versuchen
        audio = _decode_window(path, seconds, None)
        if audio.size >= min_start:
            cutoffs.append(_window_cutoff_hz(audio, min_consecutive_bins=min_consecutive_bins))
    return max(cutoffs, default=0.0)


def verify_audio_integrity(path: Path, *, timeout: int = 120) -> tuple[bool, str]:
    """Prüft den Audiostream per ffmpeg auf Dekodier- und Containerfehler.

    Wirft nie: bei Fehlern oder fehlendem ffmpeg wird ``(False, err_summary)`` geliefert.
    """
    try:
        r = _run([
            "ffmpeg", "-v", "error", "-xerror",
            "-err_detect", "+crccheck+bitstream+buffer+explode",
            *LOCAL_ONLY, "-i", _local_path(path), "-f", "null", "-",
        ], timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        log.warning("Stream-Integritätsprüfung fehlgeschlagen für %s: %s", Path(path).name, exc)
        return False, f"Timeout: {exc}"[:200]
    except (FileNotFoundError, OSError) as exc:
        log.warning("Stream-Integritätsprüfung fehlgeschlagen für %s: %s", Path(path).name, exc)
        return False, str(exc)[:200]
    if r.returncode == 0:
        return True, ""
    stderr = (r.stderr or b"").decode(errors="replace")
    summary = " ".join(stderr.split())[:200]
    if not summary:
        summary = f"ffmpeg Exit-Code {r.returncode}"
    return False, summary


def _cutoff_offsets(duration_s: float, seconds: int = 30) -> tuple[int, ...] | None:
    """Messfenster für check_file: zwei ab _MULTI_WINDOW_MIN_S, sonst None (ein Standardfenster).

    Erstes Fenster bei 60 s wie bisher, zweites bei 60 % der Dauer (mindestens direkt hinter
    dem ersten, höchstens so, dass es noch vollständig in den Track passt). Bei 5 Minuten
    also (60, 180).
    """
    if duration_s < _MULTI_WINDOW_MIN_S:
        return None
    first = 60
    second = max(first + seconds, min(int(duration_s * 0.6), int(duration_s) - seconds))
    return (first, second)


def loudness_report(path: Path) -> dict:
    """Integrierte Lautheit (LUFS), Loudness Range (LRA) und True Peak per ffmpeg-ebur128.

    Kalibrierung anhand einer Stichprobe aus Stephans eigener Sammlung (2026-09-19):
    Hard-Techno/Schranz-Master liegen dort routinemäßig bei -3.9 bis -6.8 LUFS integriert
    und 0 bis +2.0 dBFS True Peak (Inter-Sample-Peaks über 0 dBFS sind im Genre normal,
    kein Fake- oder Fehlersignal). LUFS und True Peak allein taugen deshalb nicht als
    Clipping-Filter. LRA (Loudness Range) dagegen war in derselben Stichprobe durchgehend
    ≥ 3.4 LU bei akzeptierten Tracks -> ein wirklich brickwall-gemastertes "Dauer-Clipping"
    ohne jede Dynamik zeigt sich zuverlässiger als sehr niedrige LRA, nicht als hohe Lautheit.
    """
    empty = {
        "integrated_lufs": None,
        "true_peak_dbfs": None,
        "loudness_range_lu": None,
    }
    try:
        r = _run([
            "ffmpeg", "-v", "info", *LOCAL_ONLY, "-i", _local_path(path),
            "-filter:a", "ebur128=peak=true", "-f", "null", "-",
        ], timeout=180)
    except (subprocess.SubprocessError, OSError) as e:
        log.warning("EBU-R128-Messung fehlgeschlagen für %s: %s", path.name, e)
        return empty
    stderr = (r.stderr or b"").decode(errors="replace")
    if r.returncode != 0:
        log.warning("EBU-R128-Messung fehlgeschlagen für %s (Exit-Code %d): %s",
                    path.name, r.returncode, stderr.strip()[-300:])
        return empty
    # Nur den abschließenden Summary-Block parsen, damit z. B. Kommentar-Metadaten vorab
    # keine falschen LUFS/Peak-Zeilen liefern.
    summary = stderr.rsplit("Summary:", 1)[-1] if "Summary:" in stderr else stderr
    i_matches = _LUFS_RE.findall(summary)
    p_matches = _PEAK_RE.findall(summary)
    lra_matches = _LRA_RE.findall(summary)
    return {
        "integrated_lufs": float(i_matches[-1]) if i_matches else None,
        "true_peak_dbfs": float(p_matches[-1]) if p_matches else None,
        "loudness_range_lu": float(lra_matches[-1]) if lra_matches else None,
    }


def is_vbr_mp3(path: Path) -> bool:
    """True, wenn im ersten MP3-Frame ein Xing- oder VBRI-Kopf steht.

    Beginnt die Datei mit "ID3": Tag überspringen (Größe syncsafe aus Byte 6–9, plus 10 Byte Kopf,
    plus 10 Byte Footer, wenn Flag 0x10 in Byte 5 gesetzt). Ab dort 4096 Byte lesen und
    nach b"Xing" oder b"VBRI" suchen. Jeder Fehler (Datei fehlt, zu kurz, …) -> False, wirft nie.
    """
    try:
        path = Path(path)
        with open(path, "rb") as f:
            header = f.read(10)
            if len(header) < 10:
                return False
            offset = 0
            if header[:3] == b"ID3":
                flags = header[5]
                has_footer = bool(flags & 0x10)
                tag_size = (
                    ((header[6] & 0x7F) << 21)
                    | ((header[7] & 0x7F) << 14)
                    | ((header[8] & 0x7F) << 7)
                    | (header[9] & 0x7F)
                )
                offset = 10 + tag_size + (10 if has_footer else 0)
            f.seek(offset)
            chunk = f.read(4096)
            return (b"Xing" in chunk) or (b"VBRI" in chunk)
    except Exception:
        return False


def check_file(path: Path, cfg: Config) -> dict:
    """Gibt einen Report zurück: {ok, format, bitrate_kbps, cutoff_hz, reason, ...}.

    - Lossless gilt nur, wenn die Endung in accepted_lossless steht UND der Codec verlustfrei
      ist (is_lossless_codec: alle pcm_*, flac, alac, wavpack, ape, tta). Ein Lossy-Stream
      (z. B. AAC in .wav) wird abgewiesen, ein verlustfreier Codec hinter einer nicht
      akzeptierten Endung ebenfalls.
    - cutoff <= 0.0 -> ok=False, unmeasurable=True,
      reason="Spektrum nicht messbar (Stille oder kein Signal)"
    - cutoff < limit -> ok=False, reason="{kind}, aber Spektrum endet bei ... kHz (...)"
    - cutoff >= limit -> ok=True, reason="echte Qualität"
    Bei Dateien ab _MULTI_WINDOW_MIN_S wird an zwei Stellen gemessen (Maximum zählt).
    """
    q = cfg["quality"]
    info = probe(path)
    streams = [s for s in (info.get("streams") or []) if isinstance(s, dict)]
    stream = streams[0] if streams else {}
    raw_fmt = info.get("format")
    fmt = raw_fmt if isinstance(raw_fmt, dict) else {}
    codec = stream.get("codec_name") or ""
    ext = path.suffix.lower().lstrip(".")
    bitrate = _safe_int(stream.get("bit_rate"), fmt.get("bit_rate")) // 1000
    sample_rate = _safe_int(stream.get("sample_rate"))
    try:
        duration = float(fmt.get("duration") or 0)
        if not math.isfinite(duration):
            duration = 0.0
    except (TypeError, ValueError):   # ffprobe liefert bei manchen Containern "N/A"
        duration = 0.0

    report = {
        "file": path.name, "codec": codec, "ext": ext,
        "bitrate_kbps": bitrate, "sample_rate": sample_rate,
        "cutoff_hz": None, "ok": False, "reason": "",
        "duration": duration if duration > 0 else None,
        "is_32bit_or_float": _is_32bit_stream(stream),
    }

    if not streams:
        report["reason"] = "Kein Audio-Stream gefunden"
        return report

    ext_lossless = ext in q["accepted_lossless"]
    codec_lossless = is_lossless_codec(codec)
    is_lossless = ext_lossless and codec_lossless
    is_mp3 = codec == "mp3"
    is_vbr = is_mp3 and is_vbr_mp3(path)
    report["is_vbr"] = is_vbr

    if ext_lossless and not codec_lossless:
        # Endung verspricht Lossless, im Container steckt aber Lossy (z. B. AAC/MP3 in .wav)
        report["reason"] = f"Codec {codec} nicht akzeptiert (Lossy-Stream in .{ext}-Container)"
        return report
    if is_mp3 and not is_vbr and bitrate < q["min_mp3_bitrate_kbps"]:
        report["reason"] = f"MP3 mit nur {bitrate} kbps"
        return report
    if not is_lossless and not is_mp3:
        if codec_lossless:
            report["reason"] = (
                f"Codec {codec} nicht akzeptiert (Endung .{ext} steht nicht in quality.accepted_lossless)"
            )
        else:
            report["reason"] = f"Codec {codec} nicht akzeptiert (z. B. AAC/Opus-Rip)"
        return report

    min_sr = int(q.get("min_sample_rate_hz", 44100) or 0)
    if min_sr > 0 and 0 < sample_rate < min_sr:
        report["reason"] = f"Samplerate zu niedrig ({sample_rate} Hz, Minimum {min_sr} Hz)"
        return report

    min_bins = int(q.get("cutoff_consecutive_bins", 4) or 1)
    cutoff = spectral_cutoff_hz(
        path,
        offsets=_cutoff_offsets(duration),
        min_consecutive_bins=min_bins,
    )
    report["cutoff_hz"] = round(cutoff)
    if cutoff <= 0.0:
        # Stille, ultrakurzer Ausschnitt oder nicht messbar: ohne Messung keine Freigabe.
        # Eigenes Flag, damit finalize_quality die Datei von echten Fakes trennt.
        report["unmeasurable"] = True
        report["reason"] = "Spektrum nicht messbar (Stille oder kein Signal)"
        return report
    limit = q["min_cutoff_hz_for_lossless"] if is_lossless else q["min_cutoff_hz_for_320"]
    if cutoff < limit:
        if is_lossless:
            kind = "Lossless-Container"
        elif is_vbr:
            kind = "VBR-MP3"
        else:
            kind = "320er MP3"
        report["reason"] = (
            f"{kind}, aber Spektrum endet bei {cutoff / 1000:.1f} kHz "
            f"(vermutlich hochkonvertierte Lossy-Quelle)"
        )
        return report

    min_vbr_kbps = int(q.get("min_vbr_avg_bitrate_kbps", 140) or 0)
    if is_vbr and min_vbr_kbps > 0 and 0 < bitrate < min_vbr_kbps:
        report["reason"] = f"VBR-MP3 mit nur {bitrate} kbps (Minimum {min_vbr_kbps} kbps)"
        return report

    if q.get("verify_stream_integrity", True):
        intact, detail = verify_audio_integrity(path)
        if not intact:
            if detail.startswith("Timeout:"):
                # Zeitüberschreitung beweist keine kaputte Datei (z. B. langer Track unter Last).
                log.warning("Stream-Integritätsprüfung für %s wegen Timeout übersprungen", path.name)
            else:
                report["ok"] = False
                report["corrupt"] = True
                report["reason"] = f"Beschädigte Audiodatei ({detail})"
                return report

    report["ok"] = True
    report["reason"] = "echte Qualität"

    loud = loudness_report(path)
    report["integrated_lufs"] = loud["integrated_lufs"]
    report["true_peak_dbfs"] = loud["true_peak_dbfs"]
    report["loudness_range_lu"] = loud["loudness_range_lu"]
    min_lra = q.get("min_loudness_range_lu", 2.5)
    max_tp = q.get("max_true_peak_dbfs", 3.0)
    report["clipped"] = bool(
        (loud["loudness_range_lu"] is not None and loud["loudness_range_lu"] < min_lra)
        or (loud["true_peak_dbfs"] is not None and loud["true_peak_dbfs"] >= max_tp)
    )
    return report
