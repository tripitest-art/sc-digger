"""Lautheits-Normalisierung für Downloads in der Inbox (-8.5 LUFS, samplegenau)."""
from __future__ import annotations

from dataclasses import dataclass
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

from sc_digger.cues import read_string_tags
from sc_digger.models import Config

log = logging.getLogger(__name__)

SUBFORMAT_PCM = b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
# Streaming-Größen für den 1-GB-RAM-Server: Dateien werden blockweise statt komplett im RAM verarbeitet.
_COPY_CHUNK_BYTES = 64 * 1024
_GAIN_CHUNK_FRAMES = 65536

NORM_TARGET_TAG = "SCDIGGER_NORM_TARGET"
NORM_TP_LIMIT_TAG = "SCDIGGER_NORM_TP_LIMIT"
NORM_GAIN_TAG = "SCDIGGER_GAIN_DB"
MP3_GAIN_STEP_DB = 1.50515


@dataclass
class LoudnessResult:
    """Ergebnis einer Inbox-Normalisierung."""

    status: str
    gain_db: float
    measured_lufs: float | None = None
    measured_tp: float | None = None
    final_lufs: float | None = None
    final_tp: float | None = None


def _finite_float(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def read_normalization_marker(path: Path) -> dict[str, float] | None:
    """Liest die Normalisierungs-Marker aus den Datei-Tags.

    Gibt None zurück, wenn NORM_TARGET_TAG fehlt oder unlesbar ist. Wirft nie.
    """
    try:
        raw = read_string_tags(path, (NORM_TARGET_TAG, NORM_TP_LIMIT_TAG, NORM_GAIN_TAG))
        target = _finite_float(raw.get(NORM_TARGET_TAG))
        if target is None:
            return None
        marker: dict[str, float] = {"target_lufs": target}
        tp_limit = _finite_float(raw.get(NORM_TP_LIMIT_TAG))
        if tp_limit is not None:
            marker["max_true_peak_dbfs"] = tp_limit
        gain_db = _finite_float(raw.get(NORM_GAIN_TAG))
        if gain_db is not None:
            marker["gain_db"] = gain_db
        return marker
    except Exception:
        return None


def is_already_normalized(
    path: Path,
    *,
    target_lufs: float,
    max_true_peak_dbfs: float,
    target_tol: float = 0.05,
) -> bool:
    """True, wenn ein gültiger Marker für dasselbe Zielpegel-/True-Peak-Limit vorliegt. Wirft nie."""
    try:
        marker = read_normalization_marker(path)
        if marker is None:
            return False
        t_f = _finite_float(target_lufs)
        tp_f = _finite_float(max_true_peak_dbfs)
        tol_f = _finite_float(target_tol)
        if t_f is None or tp_f is None or tol_f is None or tol_f < 0:
            return False
        if abs(marker["target_lufs"] - t_f) > tol_f:
            return False
        if "max_true_peak_dbfs" in marker:
            if abs(marker["max_true_peak_dbfs"] - tp_f) > tol_f:
                return False
        return True
    except Exception:
        return False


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

    dtype = "int16" if info.subtype == "PCM_16" else "int32"
    with (
        sf.SoundFile(str(path), "r") as src_sf,
        sf.SoundFile(
            str(enc_tmp),
            "w",
            samplerate=info.samplerate,
            channels=info.channels,
            format="FLAC",
            subtype=info.subtype,
        ) as dst_sf,
    ):
        for block in src_sf.blocks(blocksize=_GAIN_CHUNK_FRAMES, dtype=dtype, always_2d=True):
            if info.subtype == "PCM_16":
                f_samples = block.astype(np.float64)
                scaled = f_samples * factor + _tpdf_dither(f_samples.shape)
                clipped = np.clip(np.round(scaled), -32768, 32767).astype(np.int16)
                dst_sf.write(clipped)
            elif info.subtype == "PCM_24":
                samples_24 = block >> 8
                f_samples = samples_24.astype(np.float64)
                scaled = f_samples * factor + _tpdf_dither(f_samples.shape)
                clipped = np.clip(np.round(scaled), -8388608, 8388607).astype(np.int32)
                dst_sf.write(clipped << 8)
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


_MPEG1_L3_BITRATES = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG2_L3_BITRATES = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_MPEG_SAMPLERATES = {
    3: (44100, 48000, 32000),  # MPEG-1
    2: (22050, 24000, 16000),  # MPEG-2
    0: (11025, 12000, 8000),   # MPEG-2.5
}


def _mpeg_crc16(data: bytes) -> int:
    """CRC-16/IBM (Poly 0x8005, Init 0xFFFF) für geschützte MPEG-Audio-Frames."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x8005) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _read_bits(buf: bytearray | bytes, bit_offset: int, width: int = 8) -> int:
    val = 0
    for i in range(width):
        b_idx = (bit_offset + i) >> 3
        bit_idx = 7 - ((bit_offset + i) & 7)
        val = (val << 1) | ((buf[b_idx] >> bit_idx) & 1)
    return val


def _write_bits(buf: bytearray, bit_offset: int, value: int, width: int = 8) -> None:
    for i in range(width):
        b_idx = (bit_offset + i) >> 3
        bit_idx = 7 - ((bit_offset + i) & 7)
        bit = (value >> (width - 1 - i)) & 1
        if bit:
            buf[b_idx] |= 1 << bit_idx
        else:
            buf[b_idx] &= ~(1 << bit_idx)


def _parse_id3v2_end(fh: BinaryIO, file_size: int) -> int:
    fh.seek(0)
    head = fh.read(10)
    if len(head) == 10 and head[:3] == b"ID3":
        if head[3] >= 0xFF or head[4] >= 0xFF or any(b >= 0x80 for b in head[6:10]):
            raise ValueError("Ungültiger ID3v2-Header")
        size = (
            ((head[6] & 0x7F) << 21)
            | ((head[7] & 0x7F) << 14)
            | ((head[8] & 0x7F) << 7)
            | (head[9] & 0x7F)
        )
        footer = 10 if (head[5] & 0x10) else 0
        end = 10 + size + footer
        if end > file_size:
            raise ValueError("ID3v2-Header überschreitet Dateigröße")
        return end
    return 0


def _parse_mp3_frame_header(hdr: bytes) -> tuple[bool, int, int, int, int, int, int]:
    """Parst einen 4-Byte-MPEG-Layer-III-Header.

    Rückgabe: (has_crc, frame_size, side_info_size, n_granules, n_channels, side_hdr_bits, ch_info_bits)
    """
    if len(hdr) < 4 or hdr[0] != 0xFF or (hdr[1] & 0xE0) != 0xE0:
        raise ValueError("Ungültiges MP3-Syncwort")
    mpeg_id = (hdr[1] >> 3) & 0x03
    layer = (hdr[1] >> 1) & 0x03
    if mpeg_id == 1 or layer != 1:  # Nur MPEG-1/2/2.5 Layer III
        raise ValueError("Kein gültiger MPEG-Layer-III-Frame")
    has_crc = (hdr[1] & 0x01) == 0
    br_idx = (hdr[2] >> 4) & 0x0F
    sr_idx = (hdr[2] >> 2) & 0x03
    pad = (hdr[2] >> 1) & 0x01
    if br_idx == 0 or br_idx == 15 or sr_idx == 3:
        raise ValueError("Ungültige Bitrate oder Samplerate im MP3-Frame")

    samplerate = _MPEG_SAMPLERATES[mpeg_id][sr_idx]
    bitrate_kbps = (_MPEG1_L3_BITRATES if mpeg_id == 3 else _MPEG2_L3_BITRATES)[br_idx]
    bitrate_bps = bitrate_kbps * 1000
    mode = (hdr[3] >> 6) & 0x03
    n_channels = 1 if mode == 3 else 2

    if mpeg_id == 3:  # MPEG-1 (ISO/IEC 11172-3 Tabelle 2.4.1.7)
        # Jede Granule/Channel-Info ist exakt 59 Bit breit – unabhängig von window_switching_flag:
        # 12 (part2_3_length) + 9 (big_values) + 8 (global_gain, Offset 21) + 4 (scalefac_compress)
        # + 1 (window_switching_flag) + 22 (entweder 2+1+10+9 bei flag=1 ODER 15+4+3 bei flag=0)
        # + 1 (preflag) + 1 (scalefac_scale) + 1 (count1table_select) = 59 Bit.
        frame_size = (144 * bitrate_bps) // samplerate + pad
        n_granules = 2
        side_info_size = 17 if n_channels == 1 else 32
        side_hdr_bits = 18 if n_channels == 1 else 20
        ch_info_bits = 59
    else:  # MPEG-2 / 2.5 (ISO/IEC 13818-3): 12+9+8+9+1+22+0+1+1 = 63 Bit (ebenfalls konstant)
        frame_size = (72 * bitrate_bps) // samplerate + pad
        n_granules = 1
        side_info_size = 9 if n_channels == 1 else 17
        side_hdr_bits = 9 if n_channels == 1 else 10
        ch_info_bits = 63

    min_size = 4 + (2 if has_crc else 0) + side_info_size
    if frame_size < min_size:
        raise ValueError("MP3-Frame kleiner als Header + Side-Info")
    return has_crc, frame_size, side_info_size, n_granules, n_channels, side_hdr_bits, ch_info_bits


def apply_mp3_global_gain(path: Path, gain_db: float) -> tuple[bool, float]:
    """Skaliert eine MP3-Datei verlustfrei über das 8-Bit-global_gain-Feld in 1,50515-dB-Schritten.

    ID3v2, ID3v1/APEv2 und Xing/Info/VBRI-Frames bleiben byte-identisch.
    Rückgabe: (True, applied_db) bei Änderung, sonst (False, 0.0). Wirft nie.
    """
    if isinstance(gain_db, bool) or not isinstance(gain_db, (int, float)):
        return False, 0.0
    if not math.isfinite(gain_db):
        return False, 0.0
    steps = round(float(gain_db) / MP3_GAIN_STEP_DB)
    if steps == 0:
        return False, 0.0
    if not isinstance(path, Path):
        path = Path(path)
    if not path.is_file():
        return False, 0.0

    temp_out: Path | None = None
    try:
        st = path.stat()
        file_size = st.st_size
        if file_size < 16:
            return False, 0.0

        temp_out = path.with_name(f".{path.name}.tmp.{uuid.uuid4().hex}")
        audio_frames_modified = 0

        with open(path, "rb") as src, open(temp_out, "wb") as dst:
            id3_end = _parse_id3v2_end(src, file_size)
            src.seek(0)
            if id3_end > 0:
                _copy_bytes(src, dst, id3_end)

            pos = id3_end
            is_first_frame = True
            while pos < file_size:
                src.seek(pos)
                peek = src.read(8)
                if not peek:
                    break
                if peek[:3] == b"TAG" and file_size - pos == 128:
                    break
                if peek[:4] == b"TAG+" and file_size - pos in (227, 227 + 128):
                    break
                if peek == b"APETAGEX":
                    break

                src.seek(pos)
                hdr = src.read(4)
                has_crc, frame_size, side_info_size, n_granules, n_channels, side_hdr_bits, ch_info_bits = (
                    _parse_mp3_frame_header(hdr)
                )
                if pos + frame_size > file_size:
                    raise ValueError("Abgeschnittener MP3-Frame am Dateiende")

                body = src.read(frame_size - 4)
                if len(body) != frame_size - 4:
                    raise ValueError("Unerwartetes Dateiende im MP3-Frame")
                frame = bytearray(hdr + body)
                side_start = 4 + (2 if has_crc else 0)
                side_end = side_start + side_info_size

                is_vbr_header = is_first_frame and (
                    (side_end + 4 <= len(frame) and frame[side_end : side_end + 4] in (b"Xing", b"Info"))
                    or (len(frame) >= 40 and frame[36:40] == b"VBRI")
                )
                is_first_frame = False

                if not is_vbr_header:
                    side_buf = bytearray(frame[side_start:side_end])
                    for gr in range(n_granules):
                        for ch in range(n_channels):
                            gg_bit_offset = side_hdr_bits + (gr * n_channels + ch) * ch_info_bits + 21
                            gg = _read_bits(side_buf, gg_bit_offset, 8)
                            new_gg = max(0, min(255, gg + steps))
                            _write_bits(side_buf, gg_bit_offset, new_gg, 8)
                    frame[side_start:side_end] = side_buf
                    if has_crc:
                        crc = _mpeg_crc16(bytes(frame[2:4]) + bytes(frame[side_start:side_end]))
                        frame[4:6] = struct.pack(">H", crc)
                    audio_frames_modified += 1

                dst.write(frame)
                pos += frame_size

            if audio_frames_modified == 0:
                return False, 0.0

            tail = file_size - pos
            if tail > 0:
                src.seek(pos)
                _copy_bytes(src, dst, tail)

        os.chmod(temp_out, stat.S_IMODE(st.st_mode))
        os.replace(temp_out, path)
        temp_out = None
        return True, round(steps * MP3_GAIN_STEP_DB, 2)
    except Exception as e:
        log.warning("Fehler bei der Normalisierung von %s: %s", path, e)
        return False, 0.0
    finally:
        if temp_out is not None:
            try:
                if temp_out.exists():
                    temp_out.unlink()
            except Exception:
                pass


def normalize_inbox_file_result(path: Path, report: dict | None, cfg: Config) -> LoudnessResult:
    """Normalisiert eine Inbox-Datei nach cfg.raw["loudness"] und liefert ein strukturiertes LoudnessResult.

    - Bei status != "applied" (disabled, already_normalized, within_tolerance, unsupported_format, failed)
      bleibt report vollständig unverändert.
    - Bei status == "applied" werden integrated_lufs, true_peak_dbfs, gain_applied_db,
      norm_target_lufs, norm_max_true_peak_dbfs und normalization_status in report gesetzt.
    Wirft nie.
    """
    try:
        measured_lufs = _finite_float(report.get("integrated_lufs")) if isinstance(report, dict) else None
        measured_tp = _finite_float(report.get("true_peak_dbfs")) if isinstance(report, dict) else None
        if not isinstance(report, dict):
            return LoudnessResult(status="disabled", gain_db=0.0)

        loudness_cfg = (
            cfg.raw.get("loudness")
            if (cfg and hasattr(cfg, "raw") and isinstance(cfg.raw, dict))
            else None
        )
        if not isinstance(loudness_cfg, dict) or not loudness_cfg.get("normalize_inbox", False):
            return LoudnessResult(
                status="disabled",
                gain_db=0.0,
                measured_lufs=measured_lufs,
                measured_tp=measured_tp,
            )

        raw_target = loudness_cfg.get("target_lufs")
        raw_max_tp = loudness_cfg.get("max_true_peak_dbfs")
        raw_tol = loudness_cfg.get("tolerance_lu")
        raw_skip = loudness_cfg.get("skip_if_marked")
        target_lufs = float(-8.5 if raw_target is None else raw_target)
        max_true_peak_dbfs = float(-0.5 if raw_max_tp is None else raw_max_tp)
        tolerance_lu = float(0.2 if raw_tol is None else raw_tol)
        skip_if_marked = True if raw_skip is None else bool(raw_skip)
        mp3_global_gain = bool(loudness_cfg.get("mp3_global_gain", False))

        path = Path(path)
        if skip_if_marked and is_already_normalized(
            path,
            target_lufs=target_lufs,
            max_true_peak_dbfs=max_true_peak_dbfs,
        ):
            return LoudnessResult(
                status="already_normalized",
                gain_db=0.0,
                measured_lufs=measured_lufs,
                measured_tp=measured_tp,
            )

        gain = plan_gain(
            report.get("integrated_lufs"),
            report.get("true_peak_dbfs"),
            target_lufs=target_lufs,
            max_true_peak_dbfs=max_true_peak_dbfs,
            tolerance_lu=tolerance_lu,
        )
        if gain == 0.0:
            return LoudnessResult(
                status="within_tolerance",
                gain_db=0.0,
                measured_lufs=measured_lufs,
                measured_tp=measured_tp,
            )

        ext = path.suffix.lower()
        effective_gain: float
        if ext == ".mp3":
            if not mp3_global_gain:
                return LoudnessResult(
                    status="unsupported_format",
                    gain_db=0.0,
                    measured_lufs=measured_lufs,
                    measured_tp=measured_tp,
                )
            ok, applied_db = apply_mp3_global_gain(path, gain)
            if not ok or applied_db == 0.0:
                return LoudnessResult(
                    status="failed",
                    gain_db=0.0,
                    measured_lufs=measured_lufs,
                    measured_tp=measured_tp,
                )
            effective_gain = applied_db
        else:
            if not apply_gain(path, gain):
                status = "unsupported_format" if ext not in (".wav", ".aif", ".aiff", ".flac") else "failed"
                return LoudnessResult(
                    status=status,
                    gain_db=0.0,
                    measured_lufs=measured_lufs,
                    measured_tp=measured_tp,
                )
            effective_gain = gain

        final_lufs = round(measured_lufs + effective_gain, 2) if measured_lufs is not None else None
        final_tp = round(measured_tp + effective_gain, 2) if measured_tp is not None else None
        if final_lufs is not None:
            report["integrated_lufs"] = final_lufs
        if final_tp is not None:
            report["true_peak_dbfs"] = final_tp
        report["gain_applied_db"] = effective_gain
        report["norm_target_lufs"] = target_lufs
        report["norm_max_true_peak_dbfs"] = max_true_peak_dbfs
        report["normalization_status"] = "applied"
        return LoudnessResult(
            status="applied",
            gain_db=effective_gain,
            measured_lufs=measured_lufs,
            measured_tp=measured_tp,
            final_lufs=final_lufs,
            final_tp=final_tp,
        )
    except Exception as e:
        log.warning("Fehler bei der Normalisierung von %s: %s", path, e)
        return LoudnessResult(status="failed", gain_db=0.0)


def normalize_inbox_file(path: Path, report: dict | None, cfg: Config) -> float:
    """Normalisiert eine frisch geladene Inbox-Datei nach cfg.raw["loudness"] und aktualisiert report.

    Delegiert an normalize_inbox_file_result(path, report, cfg). Wirft nie.
    """
    return normalize_inbox_file_result(path, report, cfg).gain_db
