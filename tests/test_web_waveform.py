"""Unit- und API-Tests für den Waveform-Endpunkt und Cache (Triage Slice 2)."""
from __future__ import annotations

import json
import math
import os
import struct
import wave
from pathlib import Path

from fastapi.testclient import TestClient

from sc_digger.db import TrackDB, TrackRecord, TrackStatus
from sc_digger.models import Config
from sc_digger.web import waveform
from sc_digger.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "geheim-waveform-s2"
AUTH = ("sc-digger", PASSWORD)


def _write_test_wav(path: Path, *, duration_s: float = 1.0, sample_rate: int = 8000) -> Path:
    """Erzeugt eine kleine Mono-WAV: erste Hälfte leise, zweite Hälfte laut (für Peak-Prüfung)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(duration_s * sample_rate)
    half = n_samples // 2
    samples = []
    for i in range(n_samples):
        amp = 2000 if i < half else 24000
        val = int(amp * math.sin(2.0 * math.pi * 220.0 * i / sample_rate))
        samples.append(max(-32768, min(32767, val)))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{n_samples}h", *samples))
    return path


def _make_cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    cfg.raw["download"] = {
        **(cfg.raw.get("download") or {}),
        "inbox_dir": str(tmp_path / "inbox"),
        "collection_dir": str(tmp_path / "collection"),
    }
    return cfg


def test_compute_waveform_peaks_normalisiert_leise_und_laut(tmp_path: Path):
    wav = _write_test_wav(tmp_path / "track.wav", duration_s=1.0)
    res = waveform.compute_waveform_peaks(wav, bins=40)
    assert res is not None
    assert res["bins"] == 40
    assert len(res["peaks"]) == 40
    assert 0.9 <= res["duration_s"] <= 1.1
    # Erste Hälfte deutlich leiser als zweite Hälfte; Maximum auf 1.0 normiert.
    first_half_avg = sum(res["peaks"][:20]) / 20
    second_half_avg = sum(res["peaks"][20:]) / 20
    assert second_half_avg > first_half_avg * 4
    assert max(res["peaks"]) == 1.0
    assert min(res["peaks"]) >= 0.0


def test_get_or_build_waveform_nutzt_cache_und_invalidiert_bei_mtime(tmp_path: Path, monkeypatch):
    wav = _write_test_wav(tmp_path / "cached.wav", duration_s=0.5)
    cdir = tmp_path / "waveform_cache"

    calls = 0
    real_compute = waveform.compute_waveform_peaks

    def counting_compute(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_compute(*args, **kwargs)

    monkeypatch.setattr(waveform, "compute_waveform_peaks", counting_compute)

    first = waveform.get_or_build_waveform(wav, cdir, track_id=7, bins=50)
    second = waveform.get_or_build_waveform(wav, cdir, track_id=7, bins=50)
    assert first is not None and second == first
    assert calls == 1  # zweiter Aufruf kam aus dem JSON-Cache

    # Geänderte mtime invalidiert den Cache-Schlüssel.
    st = wav.stat()
    os.utime(wav, (st.st_atime, st.st_mtime + 10.0))
    third = waveform.get_or_build_waveform(wav, cdir, track_id=7, bins=50)
    assert third is not None
    assert calls == 2


def test_api_audio_waveform_liefert_peaks_und_cues(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    wav = _write_test_wav(tmp_path / "inbox" / "[42] Artist - Drop.wav", duration_s=1.0)
    cues_json = json.dumps([
        {"name": "Drop", "time": 0.6, "type": "hot", "num": 1},
        {"name": "First Kick", "time": 0.1, "type": "memory"},
    ])
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        t = db.upsert_track(TrackRecord(
            path=str(wav),
            mtime=wav.stat().st_mtime,
            size=wav.stat().st_size,
            artist="Artist",
            title="Drop",
            rb_cues=cues_json,
            duration=1.0,
            status=TrackStatus.INBOX,
        ))

    client = TestClient(create_app(cfg, password=PASSWORD))
    # Ohne Anmeldung -> 401
    assert client.get(f"/api/audio/{t.id}/waveform").status_code == 401

    resp = client.get(f"/api/audio/{t.id}/waveform?bins=60", auth=AUTH)
    assert resp.status_code == 200
    assert "max-age=3600" in resp.headers.get("cache-control", "")
    data = resp.json()
    assert data["ok"] is True
    assert data["track_id"] == t.id
    assert data["bins"] == 60
    assert len(data["peaks"]) == 60
    assert data["duration_s"] == 1.0
    assert [c["name"] for c in data["cues"]] == ["First Kick", "Drop"]


def test_api_audio_waveform_weist_pfad_ausserhalb_erlaubter_wurzeln_ab(tmp_path: Path):
    cfg = _make_cfg(tmp_path)
    outside = _write_test_wav(tmp_path / "outside" / "secret.wav", duration_s=0.5)
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        t = db.upsert_track(TrackRecord(
            path=str(outside),
            mtime=outside.stat().st_mtime,
            size=outside.stat().st_size,
            status=TrackStatus.INBOX,
        ))

    client = TestClient(create_app(cfg, password=PASSWORD))
    resp = client.get(f"/api/audio/{t.id}/waveform", auth=AUTH)
    assert resp.status_code == 404
    assert resp.json()["ok"] is False

    # Unbekannte Track-ID ebenfalls 404
    assert client.get("/api/audio/99999/waveform", auth=AUTH).status_code == 404
