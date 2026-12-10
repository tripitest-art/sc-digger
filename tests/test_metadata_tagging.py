"""Tests für Slice 3: Metadaten-Normalisierung, atomares Multi-Format-Tagging,
Rekordbox-COMM-Fix, Cover-Art und Option A (Dateinamen ohne [<sc_id>]-Präfix).
"""
from __future__ import annotations

import io
import subprocess
import unicodedata
from pathlib import Path

import numpy as np
import pytest
import yaml
from PIL import Image

from sc_digger import main as m
from sc_digger.cleanup import audit_inbox_duplicates
from sc_digger.cues import read_string_tags
from sc_digger.db import TrackDB, TrackRecord, TrackStatus
from sc_digger.metadata import (
    CleanTrackMeta,
    clean_metadata,
    prepare_artwork,
    sanitize_filename_stem,
)
from sc_digger.models import Config, Track
from sc_digger.organize import (
    SC_ID_TAG,
    organize,
    read_energy_tag,
    read_sc_id_tag,
    write_tags,
)
from sc_digger.output import find_in_inbox, inbox_track_ids
from sc_digger.rekordbox import dedupe_by_soundcloud_id, scan_inbox
from sc_digger.schema import validate_config
from sc_digger.soundcloud import SoundCloudClient

ROOT = Path(__file__).resolve().parents[1]
CASES = yaml.safe_load(
    (ROOT / "tests" / "fixtures" / "metadata_cases.yaml").read_text(encoding="utf-8")
)["cases"]


def _make_audio(tmp_path: Path, name: str) -> Path:
    raw = tmp_path / "_src.f32"
    if not raw.exists():
        raw.write_bytes(np.zeros(44100, dtype=np.float32).tobytes())
    target = tmp_path / name
    ext = target.suffix.lower()
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "f32le", "-ar", "44100", "-ac", "1", "-i", str(raw),
    ]
    if ext == ".mp3":
        cmd += ["-b:a", "320k"]
    elif ext == ".m4a":
        cmd += ["-c:a", "alac"]
    cmd.append(str(target))
    subprocess.run(cmd, check=True)
    return target


def _make_png_bytes(width: int = 1200, height: int = 1200) -> bytes:
    img = Image.new("RGBA", (width, height), color=(180, 30, 90, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_metadata_cases(case: dict):
    max_bytes = int(case.get("max_stem_bytes", 180))
    meta = clean_metadata(case["artist"], case["title"], max_stem_bytes=max_bytes)
    assert isinstance(meta, CleanTrackMeta)
    assert meta.artist == case["expected_artist"]
    assert meta.title == case["expected_title"]
    assert meta.mix_version == case["expected_mix_version"]
    assert unicodedata.is_normalized("NFC", meta.filename_stem)
    assert len(meta.filename_stem.encode("utf-8")) <= max_bytes
    if "expected_stem" in case:
        assert meta.filename_stem == case["expected_stem"]


def test_sanitize_filename_stem_empty_and_multibyte_boundary():
    assert sanitize_filename_stem("🔥🔥🔥...") == "track"
    stem = sanitize_filename_stem("ä" * 100, max_bytes=15)
    assert len(stem.encode("utf-8")) <= 15
    assert stem == "ä" * 7  # 7 * 2 Bytes = 14 <= 15, kein kaputtes UTF-8


def test_prepare_artwork_resizes_to_baseline_jpeg_and_handles_invalid():
    assert prepare_artwork(b"") is None
    assert prepare_artwork(b"not-an-image") is None

    raw = _make_png_bytes(1400, 1000)
    res = prepare_artwork(raw, max_px=600, max_kb=200)
    assert res is not None
    data, mime = res
    assert mime == "image/jpeg"
    assert len(data) <= 200 * 1024
    with Image.open(io.BytesIO(data)) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        assert max(out.size) <= 600
        assert not out.info.get("progressive", False)


@pytest.mark.parametrize("ext", [".mp3", ".flac", ".aiff", ".wav", ".m4a"])
def test_write_tags_roundtrip_all_formats(tmp_path: Path, ext: str):
    path = _make_audio(tmp_path, f"track{ext}")
    art = prepare_artwork(_make_png_bytes(900, 900), max_px=400, max_kb=200)
    assert art is not None

    ok = write_tags(
        path,
        artist="Kobosil",
        title="44 (VRTGØ Edit)",
        bpm=158.2,
        key_name="Cm",
        key_camelot="5A",
        genre="Schranz",
        comment="Score: 92p | Key: 5A",
        url="https://soundcloud.com/kobosil/44",
        energy=4,
        sc_id=987654321,
        artwork=art,
    )
    assert ok is True

    # SCDIGGER_SC_ID & Energy über einheitliche Reader lesbar
    assert read_sc_id_tag(path) == 987654321
    assert read_string_tags(path, (SC_ID_TAG,))[SC_ID_TAG] == "987654321"
    assert read_energy_tag(path) == 4

    # Zweites write_tags mit neuem Cover ersetzt ohne Duplikate; artwork=None erhält Cover
    art2 = prepare_artwork(_make_png_bytes(300, 300), max_px=300, max_kb=100)
    assert write_tags(path, artist="Kobosil", title="44 (VRTGØ Edit)", artwork=art2) is True
    assert write_tags(path, artist="Kobosil", title="44 (VRTGØ Edit)", artwork=None) is True

    if ext in (".mp3", ".aiff", ".wav"):
        import mutagen
        audio = mutagen.File(str(path))
        tags = audio.tags if hasattr(audio, "tags") and audio.tags is not None else audio
        comms = tags.getall("COMM")
        assert len(comms) == 1
        assert comms[0].desc == ""
        assert comms[0].text[0] == "Score: 92p | Key: 5A"
        assert tags["TKEY"].text[0] == "5A"
        assert tags["TXXX:INITIALKEY"].text[0] == "Cm"
        assert tags["WXXX:SoundCloud"].url == "https://soundcloud.com/kobosil/44"
        apics = [v for k, v in tags.items() if k.startswith("APIC")]
        assert len(apics) == 1
        assert apics[0].type == 3
        assert apics[0].data == art2[0]
    elif ext == ".flac":
        from mutagen.flac import FLAC
        audio = FLAC(str(path))
        assert audio["initialkey"][0] == "5A"
        assert audio["initialkey_name"][0] == "Cm"
        assert audio["url"][0] == "https://soundcloud.com/kobosil/44"
        assert len(audio.pictures) == 1
        assert audio.pictures[0].type == 3
        assert audio.pictures[0].data == art2[0]
    elif ext == ".m4a":
        from mutagen.mp4 import MP4
        audio = MP4(str(path))
        assert audio["----:com.apple.iTunes:INITIALKEY"][0] == b"5A"
        assert audio["----:com.apple.iTunes:INITIALKEY_NAME"][0] == b"Cm"
        assert audio["----:com.apple.iTunes:URL"][0] == b"https://soundcloud.com/kobosil/44"
        assert "5A" in audio["\xa9cmt"][0]
        assert len(audio["covr"]) == 1
        assert bytes(audio["covr"][0]) == art2[0]


def test_option_a_clean_filename_and_sc_id_resolution(tmp_path: Path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    db_path = tmp_path / "tracks.sqlite"

    # Neue Option-A-Datei ohne [<sc_id>]-Präfix, aber mit SCDIGGER_SC_ID-Tag
    src1 = _make_audio(tmp_path, "raw1.flac")
    assert write_tags(
        src1,
        artist="Svetec",
        title="Hard Floor (Original Mix)",
        bpm=155.0,
        key_camelot="5A",
        key_name="Cm",
        sc_id=123456,
    )
    meta = clean_metadata("HATE", "Svetec - Hard Floor (Original Mix)")
    dest1 = organize(src1, inbox, bpm=155.0, key_camelot="5A", filename_stem=meta.filename_stem)
    assert dest1.name == "Svetec - Hard Floor (Original Mix).flac"
    assert not dest1.name.startswith("[123456]")

    # TrackDB-Eintrag anlegen (wie finish_file)
    db = TrackDB(db_path)
    try:
        db.upsert_track(
            TrackRecord(
                path=str(dest1),
                mtime=dest1.stat().st_mtime,
                size=dest1.stat().st_size,
                artist="Svetec",
                title="Hard Floor (Original Mix)",
                bpm=155.0,
                key_camelot="5A",
                key_name="Cm",
                sc_id=123456,
                status=TrackStatus.INBOX,
            )
        )
    finally:
        db.close()

    assert find_in_inbox(inbox, 123456, track_db_path=db_path) == dest1
    assert 123456 in inbox_track_ids(inbox, track_db_path=db_path)

    # Zweite Datei derselben SC-ID (Altdatei mit [<sc_id>] im Root) -> Dedupe & Cleanup erkennen beide!
    legacy = _make_audio(inbox, "[123456] Svetec - Hard Floor.flac")
    scanned = scan_inbox(inbox)
    assert len(scanned) == 2
    assert all(t.sc_id == "123456" for t in scanned)

    deduped = dedupe_by_soundcloud_id(scanned)
    assert len(deduped) == 1
    assert deduped[0].path == dest1  # getaggt & tieferer Pfad gewinnt

    groups = audit_inbox_duplicates(inbox)
    assert len(groups) == 1
    assert groups[0].soundcloud_id == "123456"
    assert groups[0].keep.path == dest1
    assert [d.path for d in groups[0].duplicates] == [legacy]


def test_finish_file_records_tagging_problem_on_false_not_none(tmp_path: Path, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    cfg = Config.load(ROOT / "config.yaml")
    cfg = Config({
        **cfg.raw,
        "download": {**cfg.raw["download"], "inbox_dir": str(inbox), "collection_dir": str(tmp_path / "coll")},
        "organize": {**cfg.raw["organize"], "enabled": False, "detect_bpm": False, "detect_key": False, "write_tags": True},
        "state": {**cfg.raw["state"], "track_db_path": ""},
    })

    def _track():
        return Track(
            id=42, title="T", url="https://soundcloud.com/a/t", artist="A",
            artist_url="https://soundcloud.com/a", created_at="2026-01-01T00:00:00Z",
            duration_ms=180000, genre="Schranz", tags=[], description="",
            bpm=155.0, plays=10, likes=1, reposts=0, comments=0,
            downloadable=True, has_downloads_left=True,
            purchase_url=None, purchase_title=None,
        )

    f1 = _make_audio(inbox, "a.flac")
    monkeypatch.setattr(m, "finalize_quality", lambda t, p, ib, c: p)
    monkeypatch.setattr(m, "analyze_track_structure", lambda p: (None, []))
    monkeypatch.setattr(m, "write_tags", lambda p, **kw: False)
    t_false = _track()
    m.finish_file(t_false, f1, inbox, cfg)
    assert "Tagging" in t_false.problems

    monkeypatch.setattr(m, "write_tags", lambda p, **kw: None)
    t_none = _track()
    m.finish_file(t_none, f1, inbox, cfg)
    assert "Tagging" not in t_none.problems


def test_soundcloud_to_track_artwork_url_and_config_schema():
    raw = {
        "id": 99,
        "kind": "track",
        "title": "Test",
        "permalink_url": "https://soundcloud.com/a/t",
        "user": {"username": "A", "permalink_url": "https://soundcloud.com/a"},
        "artwork_url": "https://i1.sndcdn.com/artworks-abc-large.jpg",
    }
    tr = SoundCloudClient._to_track(raw)
    assert tr is not None
    assert tr.artwork_url == "https://i1.sndcdn.com/artworks-abc-large.jpg"

    cfg = Config.load(ROOT / "config.yaml")
    problems = validate_config(cfg.raw)
    assert [p for p in problems if p.level == "error"] == []
