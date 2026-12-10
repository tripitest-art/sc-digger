"""Lautheits-Normalisierung für Downloads in der Inbox (-8.5 LUFS, samplegenau)."""
from __future__ import annotations

import logging
import math
import os
from pathlib import Path
import stat
import struct
from typing import BinaryIO
import uuid

import numpy as np
import soundfile as sf

from sc_digger.models import Config

log = logging.getLogger(__name__)

SUBFORMAT_PCM = b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
# Streaming-Größen für den 1-GB-RAM-Server: Dateien werden blockweise statt komplett im RAM verarbeitet.
_COPY_CHUNK_BYTES = 64 * 1024
_GAIN_CHUNK_FRAMES = 65536


def plan_gain(
    lufs: float | None,
    true_peak_dbfs: float | None,
    *,
    target_lufs: float = -8.5,
    max_true_peak_dbfs: float = -0.5,
    tolerance_lu: float = 0.2,
) -> float:
    """Gain in dB, der den Track auf target_lufs bringt, auf 2 Nachkommastellen gerundet.

    - lufs None -> 0.0
    - gain = target_lufs - lufs
    - gain < 0 (Absenken): immer voll; true_peak_dbfs spielt keine Rolle (auch None ist ok).
    - gain > 0 (Anheben): true_peak_dbfs None -> 0.0; sonst höchstens
      max_true_peak_dbfs - true_peak_dbfs, nie unter 0. Kein Limiter, nie.
    - |gain| <= tolerance_lu (nach der Headroom-Begrenzung) -> 0.0
    Wirft nie.
    """
    try:
        if lufs is None or isinstance(lufs, bool):
            return 0.0
        lufs_f = float(lufs)
        target_f = float(target_lufs)
        tol_f = float(tolerance_lu)
        if not (math.isfinite(lufs_f) and math.isfinite(target_f) and math.isfinite(tol_f)):
            return 0.0
        gain = target_f - lufs_f
        if gain < 0:
            effective = gain
        elif gain > 0:
            if true_peak_dbfs is None or isinstance(true_peak_dbfs, bool):
                return 0.0
            tp_f = float(true_peak_dbfs)
            max_tp_f = float(max_true_peak_dbfs)
            if not (math.isfinite(tp_f) and math.isfinite(max_tp_f)):
                return 0.0
            headroom = max_tp_f - tp_f
            if headroom <= 0:
                return 0.0
            effective = min(gain, headroom)
        else:
            return 0.0

        if not math.isfinite(effective) or abs(effective) <= tol_f:
            return 0.0

        return round(effective, 2)
    except Exception:
        return 0.0


def _tpdf_dither(shape: tuple[int, ...] | int) -> np.ndarray:
    """TPDF-Dither (Dreiecksverteilung im Bereich [-1.0, 1.0] LSB)."""
    return np.random.uniform(-0.5, 0.5, size=shape) + np.random.uniform(-0.5, 0.5, size=shape)


def _copy_bytes(src: BinaryIO, dst: BinaryIO, length: int) -> None:
    """Kopiert genau length Bytes blockweise von src nach dst."""
    remaining = length
    while remaining > 0:
        chunk = src.read(min(remaining, _COPY_CHUNK_BYTES))
        if not chunk:
            raise IOError("Unerwartetes Dateiende beim Kopieren der Audiodatei")
        dst.write(chunk)
        remaining -= len(chunk)


def _scale_pcm_chunk(raw_audio: bytes, factor: float, bits: int, endian: str) -> bytes:
    """Skaliert einen PCM-Block (16/24/32 Bit, Little- oder Big-Endian) mit TPDF-Dither."""
    if not raw_audio:
        return b""
    if bits == 16:
        dtype = f"{endian}i2"
        samples = np.frombuffer(raw_audio, dtype=dtype).astype(np.float64)
        scaled = samples * factor + _tpdf_dither(samples.shape)
        clipped = np.clip(np.round(scaled), -32768, 32767).astype(dtype)
        return clipped.tobytes()
    if bits == 24:
        raw_u8 = np.frombuffer(raw_audio, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        if endian == "<":
            i = raw_u8[:, 0] | (raw_u8[:, 1] << 8) | (raw_u8[:, 2] << 16)
        else:
            i = (raw_u8[:, 0] << 16) | (raw_u8[:, 1] << 8) | raw_u8[:, 2]
        samples = np.where(i >= 1 << 23, i - (1 << 24), i).astype(np.float64)
        scaled = samples * factor + _tpdf_dither(samples.shape)
        clipped = np.clip(np.round(scaled), -8388608, 8388607).astype(f"{endian}i4")
        view = clipped.view(np.uint8).reshape(-1, 4)
        return (view[:, :3] if endian == "<" else view[:, 1:4]).tobytes()
    if bits == 32:
        dtype = f"{endian}i4"
        samples = np.frombuffer(raw_audio, dtype=dtype).astype(np.float64)
        scaled = samples * factor + _tpdf_dither(samples.shape)
        clipped = np.clip(np.round(scaled), -2147483648, 2147483647).astype(dtype)
        return clipped.tobytes()
    raise ValueError(f"Nicht unterstützte Bittiefe: {bits}")


def _stream_replace_pcm(
    src: BinaryIO,
    dst: BinaryIO,
    *,
    file_size: int,
    sample_start: int,
    sample_size: int,
    block_align: int,
    bits: int,
    endian: str,
    factor: float,
) -> bool:
    """Streamt eine WAV-/AIFF-Datei blockweise nach dst und ersetzt nur den PCM-Bereich."""
    src.seek(0)
    _copy_bytes(src, dst, sample_start)

    chunk_bytes = max(block_align, _GAIN_CHUNK_FRAMES * block_align)
    remaining = sample_size
    while remaining > 0:
        to_read = min(remaining, chunk_bytes)
        buf = src.read(to_read)
        if len(buf) != to_read:
            return False
        new_chunk = _scale_pcm_chunk(buf, factor, bits, endian)
        if len(new_chunk) != to_read:
            return False
        dst.write(new_chunk)
        remaining -= to_read

    tail_size = file_size - (sample_start + sample_size)
    if tail_size > 0:
        _copy_bytes(src, dst, tail_size)
    return dst.tell() == file_size


def _inspect_wav(src: BinaryIO, file_size: int) -> tuple[int, int, int, int] | None:
    """Liest die RIFF/WAVE-Struktur ohne den data-Chunk in den RAM zu laden.

    Rückgabe: (data_pos, data_size, block_align, bits_per_sample) oder None.
    """
    if file_size < 12:
        return None
    src.seek(0)
    header = src.read(12)
    if len(header) < 12 or header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        return None

    pos = 12
    fmt_payload: bytes | None = None
    data_pos: int | None = None
    data_size: int | None = None

    while pos + 8 <= file_size:
        src.seek(pos)
        chdr = src.read(8)
        if len(chdr) < 8:
            return None
        cid = chdr[:4]
        (csize,) = struct.unpack("<I", chdr[4:8])
        p_start = pos + 8
        if p_start + csize > file_size:
            return None  # Unvollständiger Chunk
        if cid == b"fmt ":
            if csize > 4096:
                return None
            fmt_payload = src.read(csize)
        elif cid == b"data":
            data_pos = p_start
            data_size = csize
        pos += 8 + csize + (csize % 2)

    if fmt_payload is None or data_pos is None or data_size is None or len(fmt_payload) < 16:
        return None

    wFormatTag, nChannels, _nSamplesPerSec, _nAvgBytesPerSec, nBlockAlign, wBitsPerSample = (
        struct.unpack("<HHIIHH", fmt_payload[:16])
    )

    if wFormatTag == 1:
        if wBitsPerSample not in (16, 24, 32):
            return None
    elif wFormatTag == 0xFFFE:  # WAVE_FORMAT_EXTENSIBLE
        if len(fmt_payload) < 40:
            return None
        cbSize = struct.unpack("<H", fmt_payload[16:18])[0]
        if cbSize < 22:
            return None
        subformat = fmt_payload[24:40]
        if subformat != SUBFORMAT_PCM or wBitsPerSample not in (16, 24, 32):
            return None
    else:
        return None

    bytes_per_sample = wBitsPerSample // 8
    expected_align = nChannels * bytes_per_sample
    if nBlockAlign != expected_align or nBlockAlign <= 0:
        return None
    if data_size <= 0 or data_size % nBlockAlign != 0:
        return None

    return data_pos, data_size, nBlockAlign, wBitsPerSample


def _inspect_aiff(src: BinaryIO, file_size: int) -> tuple[int, int, int, int] | None:
    """Liest die FORM/AIFF-Struktur ohne den SSND-Chunk in den RAM zu laden.

    Rückgabe: (sample_start, sample_size, block_align, sample_size_bits) oder None.
    """
    if file_size < 12:
        return None
    src.seek(0)
    header = src.read(12)
    if len(header) < 12 or header[:4] != b"FORM" or header[8:12] != b"AIFF":
        return None

    pos = 12
    comm_payload: bytes | None = None
    ssnd_pos: int | None = None
    ssnd_size: int | None = None

    while pos + 8 <= file_size:
        src.seek(pos)
        chdr = src.read(8)
        if len(chdr) < 8:
            return None
        cid = chdr[:4]
        (csize,) = struct.unpack(">I", chdr[4:8])
        p_start = pos + 8
        if p_start + csize > file_size:
            return None
        if cid == b"COMM":
            if csize > 4096:
                return None
            comm_payload = src.read(csize)
        elif cid == b"SSND":
            ssnd_pos = p_start
            ssnd_size = csize
        pos += 8 + csize + (csize % 2)

    if comm_payload is None or ssnd_pos is None or ssnd_size is None:
        return None
    if len(comm_payload) < 8 or ssnd_size < 8:
        return None

    numChannels, _numSampleFrames, sampleSize = struct.unpack(">hIh", comm_payload[:8])
    if numChannels <= 0 or sampleSize not in (16, 24, 32):
        return None

    src.seek(ssnd_pos)
    ssnd_hdr = src.read(8)
    if len(ssnd_hdr) < 8:
        return None
    offset, _blockSize = struct.unpack(">II", ssnd_hdr)
    sample_start = ssnd_pos + 8 + offset
    sample_size = ssnd_size - 8 - offset

    if sample_start + sample_size > ssnd_pos + ssnd_size or sample_size <= 0:
        return None

    bytes_per_sample = sampleSize // 8
    block_align = numChannels * bytes_per_sample
    if block_align <= 0 or sample_size % block_align != 0:
        return None

    return sample_start, sample_size, block_align, sampleSize


def _parse_flac_blocks(data: bytes) -> tuple[list[tuple[int, bytes]], int]:
    """Liest die Metadaten-Blöcke einer FLAC-Datei aus einem Bytes-Puffer ein."""
    if len(data) < 4 or data[:4] != b"fLaC":
        raise ValueError("Kein gültiger FLAC-Header")
    blocks: list[tuple[int, bytes]] = []
    pos = 4
    last = False
    while not last:
        if pos + 4 > len(data):
            raise ValueError("FLAC-Metadaten unvollständig")
        hdr = data[pos]
        last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        size = int.from_bytes(data[pos + 1 : pos + 4], "big")
        pos += 4
        if pos + size > len(data):
            raise ValueError("FLAC-Block unvollständig")
        blocks.append((btype, data[pos : pos + size]))
        pos += size
    return blocks, pos


def _read_flac_blocks_from_file(fh: BinaryIO) -> tuple[list[tuple[int, bytes]], int]:
    """Liest nur die FLAC-Metadaten-Blöcke streamend aus einer geöffneten Datei."""
    fh.seek(0)
    magic = fh.read(4)
    if magic != b"fLaC":
        raise ValueError("Kein gültiger FLAC-Header")
    blocks: list[tuple[int, bytes]] = []
    last = False
    while not last:
        hdr_bytes = fh.read(4)
        if len(hdr_bytes) < 4:
            raise ValueError("FLAC-Metadaten unvollständig")
        hdr = hdr_bytes[0]
        last = bool(hdr & 0x80)
        btype = hdr & 0x7F
        size = int.from_bytes(hdr_bytes[1:4], "big")
        body = fh.read(size)
        if len(body) != size:
            raise ValueError("FLAC-Block unvollständig")
        blocks.append((btype, body))
    return blocks, fh.tell()


def _apply_gain_flac_stream(path: Path, dst: BinaryIO, factor: float, temp_files: list[Path]) -> bool:
    """FLAC: Audio neu kodieren, STREAMINFO aktualisieren, Metadaten-Blöcke erhalten und Audio streamen."""
    with open(path, "rb") as fh:
        orig_blocks, _ = _read_flac_blocks_from_file(fh)
    if not orig_blocks or orig_blocks[0][0] != 0:
        return False

    info = sf.info(str(path))
    if info.format != "FLAC" or info.subtype not in ("PCM_16", "PCM_24"):
        return False

    enc_tmp = path.with_name(f".{path.name}.enc.{uuid.uuid4().hex}.flac")
    temp_files.append(enc_tmp)

    if info.subtype == "PCM_16":
        samples, sr = sf.read(str(path), dtype="int16")
        f_samples = samples.astype(np.float64)
        scaled = f_samples * factor + _tpdf_dither(f_samples.shape)
        clipped = np.clip(np.round(scaled), -32768, 32767).astype(np.int16)
        sf.write(str(enc_tmp), clipped, sr, subtype="PCM_16", format="FLAC")
    elif info.subtype == "PCM_24":
        samples_32, sr = sf.read(str(path), dtype="int32")
        samples_24 = samples_32 >> 8
        f_samples = samples_24.astype(np.float64)
        scaled = f_samples * factor + _tpdf_dither(f_samples.shape)
        clipped = np.clip(np.round(scaled), -8388608, 8388607).astype(np.int32)
        to_write = clipped << 8
        sf.write(str(enc_tmp), to_write, sr, subtype="PCM_24", format="FLAC")
    else:
        return False

    enc_size = enc_tmp.stat().st_size
    with open(enc_tmp, "rb") as enc_fh:
        enc_blocks, enc_audio_start = _read_flac_blocks_from_file(enc_fh)
        enc_streaminfo = enc_blocks[0][1]

        # STREAMINFO (0) durch Encoder-Block ersetzen; SEEKTABLE (3) verwerfen; alle anderen erhalten
        final_blocks = [(0, enc_streaminfo)] + [b for b in orig_blocks if b[0] not in (0, 3)]

        dst.write(b"fLaC")
        for i, (btype, bdata) in enumerate(final_blocks):
            is_last = (i == len(final_blocks) - 1)
            hdr = (0x80 if is_last else 0x00) | (btype & 0x7F)
            dst.write(bytes([hdr]) + len(bdata).to_bytes(3, "big") + bdata)
        _copy_bytes(enc_fh, dst, enc_size - enc_audio_start)
    return True


def apply_gain(path: Path, gain_db: float) -> bool:
    """Skaliert die Audiodaten von path in place um gain_db. True, wenn die Datei geändert wurde.

    Unterstützt: WAV (PCM 16/24/32 Bit, auch WAVE_FORMAT_EXTENSIBLE mit PCM-Subformat),
    AIFF (PCM 16/24/32 Bit; kein AIFC), FLAC (16/24 Bit).
    Alles andere (MP3, M4A, Float-WAV, AIFC, 8 Bit, kaputte Dateien …) -> False, Datei unverändert.
    gain_db == 0.0 -> False, Datei unverändert.

    Pflicht:
    - Samplerate, Bittiefe, Kanalzahl und Sample-Anzahl bleiben gleich, kein Versatz
      (Rekordbox/Engine speichern Cues und Beatgrids als Position in ihrer Datenbank).
    - WAV/AIFF: nur die Samples im data- bzw. SSND-Chunk werden blockweise ersetzt (gleiche Länge,
      geringer RAM-Bedarf). Alle anderen Chunks, Pad-Bytes, die Chunk-Reihenfolge, der SSND-Kopf
      (offset/blockSize) und die Dateigröße bleiben byte-identisch. Kein Neu-Rendern in einen neuen
      Container (ffmpeg und soundfile verwerfen unbekannte Chunks).
    - FLAC: Audio neu kodieren. STREAMINFO des Encoders (neue MD5, gleiche Werte sonst) ist der
      erste Block; alle übrigen Metadaten-Blöcke der Originaldatei außer SEEKTABLE (Byte-Offsets
      stimmen nicht mehr) werden byte-identisch und in der Originalreihenfolge übernommen
      (VORBIS_COMMENT, PICTURE, APPLICATION, CUESHEET, PADDING). Letzter Block trägt das Last-Flag.
    - Rundung mit TPDF-Dither (±1 LSB); bei Übersteuerung sättigen statt umklappen.
    - Atomar: Temp-Datei im selben Ordner schreiben, dann os.replace(). Bei jedem Fehler:
      log.warning (mit „Normalisierung“ im Text), Temp-Datei entfernen, Original unverändert,
      False. Wirft nie.
    """
    if isinstance(gain_db, bool) or not isinstance(gain_db, (int, float)):
        return False
    if not math.isfinite(gain_db) or gain_db == 0.0:
        return False
    if not isinstance(path, Path):
        path = Path(path)
    if not path.is_file():
        return False

    temp_files: list[Path] = []
    try:
        st = path.stat()
        file_size = st.st_size
        if file_size < 12:
            return False

        with open(path, "rb") as probe_fh:
            head = probe_fh.read(12)

        factor = 10.0 ** (gain_db / 20.0)
        is_wav = head[:4] == b"RIFF" and head[8:12] == b"WAVE"
        is_aiff = head[:4] == b"FORM" and head[8:12] == b"AIFF"
        is_flac = head[:4] == b"fLaC"
        if not (is_wav or is_aiff or is_flac):
            return False

        # Struktur vor dem Anlegen einer Temp-Datei prüfen (WAV/AIFF)
        wav_info: tuple[int, int, int, int] | None = None
        aiff_info: tuple[int, int, int, int] | None = None
        if is_wav:
            with open(path, "rb") as src:
                wav_info = _inspect_wav(src, file_size)
            if wav_info is None:
                return False
        elif is_aiff:
            with open(path, "rb") as src:
                aiff_info = _inspect_aiff(src, file_size)
            if aiff_info is None:
                return False

        temp_out = path.with_name(f".{path.name}.tmp.{uuid.uuid4().hex}")
        temp_files.append(temp_out)

        ok = False
        if wav_info is not None:
            data_pos, data_size, block_align, bits = wav_info
            with open(path, "rb") as src, open(temp_out, "wb") as dst:
                ok = _stream_replace_pcm(
                    src, dst,
                    file_size=file_size,
                    sample_start=data_pos,
                    sample_size=data_size,
                    block_align=block_align,
                    bits=bits,
                    endian="<",
                    factor=factor,
                )
        elif aiff_info is not None:
            sample_start, sample_size, block_align, bits = aiff_info
            with open(path, "rb") as src, open(temp_out, "wb") as dst:
                ok = _stream_replace_pcm(
                    src, dst,
                    file_size=file_size,
                    sample_start=sample_start,
                    sample_size=sample_size,
                    block_align=block_align,
                    bits=bits,
                    endian=">",
                    factor=factor,
                )
        elif is_flac:
            with open(temp_out, "wb") as dst:
                ok = _apply_gain_flac_stream(path, dst, factor, temp_files)

        if not ok:
            return False

        os.chmod(temp_out, stat.S_IMODE(st.st_mode))
        os.replace(temp_out, path)
        temp_files.remove(temp_out)
        return True
    except Exception as e:
        log.warning("Fehler bei der Normalisierung von %s: %s", path, e)
        return False
    finally:
        for tmp in temp_files:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass


def normalize_inbox_file(path: Path, report: dict | None, cfg: Config) -> float:
    """Normalisiert eine frisch geladene Inbox-Datei nach cfg.raw["loudness"] und aktualisiert report.

    - Abschnitt "loudness" fehlt, normalize_inbox falsch oder report kein dict -> 0.0, nichts passiert.
    - gain = plan_gain(report.get("integrated_lufs"), report.get("true_peak_dbfs"),
                       target_lufs=<target_lufs, Default -8.5>,
                       max_true_peak_dbfs=<max_true_peak_dbfs, Default -0.5>)
    - gain == 0.0 oder apply_gain(path, gain) False -> 0.0, report unverändert.
    - Sonst report in place: integrated_lufs += gain; true_peak_dbfs += gain (falls nicht None);
      loudness_range_lu unverändert; neuer Schlüssel "gain_applied_db" = gain. Rückgabe gain.
      (Keine Neumessung: lineare Verstärkung verschiebt LUFS und True Peak exakt um gain.)
    Wirft nie.
    """
    try:
        if not isinstance(report, dict):
            return 0.0
        loudness_cfg = (
            cfg.raw.get("loudness")
            if (cfg and hasattr(cfg, "raw") and isinstance(cfg.raw, dict))
            else None
        )
        if not isinstance(loudness_cfg, dict) or not loudness_cfg.get("normalize_inbox", False):
            return 0.0

        raw_target = loudness_cfg.get("target_lufs")
        raw_max_tp = loudness_cfg.get("max_true_peak_dbfs")
        target_lufs = float(-8.5 if raw_target is None else raw_target)
        max_true_peak_dbfs = float(-0.5 if raw_max_tp is None else raw_max_tp)

        gain = plan_gain(
            report.get("integrated_lufs"),
            report.get("true_peak_dbfs"),
            target_lufs=target_lufs,
            max_true_peak_dbfs=max_true_peak_dbfs,
        )
        if gain == 0.0:
            return 0.0

        if not apply_gain(path, gain):
            return 0.0

        if report.get("integrated_lufs") is not None:
            report["integrated_lufs"] = round(float(report["integrated_lufs"]) + gain, 2)
        if report.get("true_peak_dbfs") is not None:
            report["true_peak_dbfs"] = round(float(report["true_peak_dbfs"]) + gain, 2)
        report["gain_applied_db"] = gain
        return gain
    except Exception as e:
        log.warning("Fehler bei der Normalisierung von %s: %s", path, e)
        return 0.0
