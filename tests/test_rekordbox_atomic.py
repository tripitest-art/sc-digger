"""Tests für Slice 4: modularer & atomarer Rekordbox-XML-Export, Cue-Tags und Merge."""
from __future__ import annotations

import json
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import pytest

from sc_digger import audit, cues, main as m, rekordbox as rb, schema
from sc_digger.db import QualityStatus, TrackDB, TrackRecord, TrackStatus
from sc_digger.models import Config, Track
from sc_digger.structure import Segment

ROOT = Path(__file__).resolve().parents[1]


def _make_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", "anoisesrc=d=1:c=pink:r=44100:a=0.2",
            "-ac", "1", str(path),
        ],
        check=True,
    )
    return path


def _inbox_track(
    path: Path,
    *,
    title: str = "Test Track",
    artist: str = "Artist",
    bpm: float | None = 150.0,
    key: str = "6A",
    added: datetime | None = None,
    first_kick_s: float | None = 1.0,
    drop_s: float | None = None,
    drop2_s: float | None = None,
    breakdown_s: float | None = None,
    outro_s: float | None = None,
) -> rb.InboxTrack:
    return rb.InboxTrack(
        path=path,
        title=title,
        artist=artist,
        genre="Schranz",
        bpm=bpm,
        key=key,
        comment="",
        duration_s=240.0,
        size=1024,
        added=added or datetime(2026, 10, 1, 12, 0),
        first_kick_s=first_kick_s,
        drop_s=drop_s,
        drop2_s=drop2_s,
        breakdown_s=breakdown_s,
        outro_s=outro_s,
    )


def _cfg(tmp_path: Path, **rb_extra) -> Config:
    c = Config.load(ROOT / "config.yaml")
    inbox = tmp_path / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    c.raw["download"] = {
        **c["download"],
        "inbox_dir": str(inbox),
        "collection_dir": str(tmp_path / "Schranz"),
    }
    c.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    c.raw["rekordbox"] = {
        **c["rekordbox"],
        "xml_enabled": True,
        "xml_path": str(inbox / "sc-digger.xml"),
        "path_map": {str(inbox): "Z:/Inbox"},
        **rb_extra,
    }
    return c


def test_write_xml_atomic_backup_und_crash_sicherheit(tmp_path: Path, monkeypatch):
    """Erstschreiben legt keine .bak an; zweites Schreiben sichert .bak; Crash vor os.replace lässt Original intakt."""
    xml_path = tmp_path / "sc-digger.xml"
    xml1 = rb.build_xml([_inbox_track(tmp_path / "[1] A.mp3")], {str(tmp_path): "Z:/Inbox"})
    xml2 = rb.build_xml([
        _inbox_track(tmp_path / "[1] A.mp3"),
        _inbox_track(tmp_path / "[2] B.mp3"),
    ], {str(tmp_path): "Z:/Inbox"})

    rb.write_xml_atomic(xml1, xml_path, backup=True)
    assert xml_path.is_file()
    bak_path = xml_path.with_name("sc-digger.xml.bak")
    assert not bak_path.exists()

    # Zweites Schreiben legt .bak mit dem Stand von xml1 an.
    rb.write_xml_atomic(xml2, xml_path, backup=True)
    assert bak_path.is_file()
    assert ET.fromstring(bak_path.read_text(encoding="utf-8")).find("COLLECTION").get("Entries") == "1"
    assert ET.fromstring(xml_path.read_text(encoding="utf-8")).find("COLLECTION").get("Entries") == "2"

    # Crash bei os.replace für die Zieldatei lässt Original unberührt und hinterlässt keine .tmp-Leichen.
    real_replace = rb.os.replace

    def failing_replace(src, dst):
        if Path(dst) == xml_path:
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(rb.os, "replace", failing_replace)
    with pytest.raises(OSError, match="disk full"):
        rb.write_xml_atomic(xml1, xml_path, backup=True)

    assert ET.fromstring(xml_path.read_text(encoding="utf-8")).find("COLLECTION").get("Entries") == "2"
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".")]
    assert leftovers == []


def test_write_xml_atomic_ungueltiges_xml_wirft_value_error(tmp_path: Path):
    xml_path = tmp_path / "sc-digger.xml"
    xml_path.write_text("<DJ_PLAYLISTS><COLLECTION Entries='1'/></DJ_PLAYLISTS>", encoding="utf-8")
    before = xml_path.read_text(encoding="utf-8")

    with pytest.raises(ValueError, match="Ungültiges XML"):
        rb.write_xml_atomic("<DJ_PLAYLISTS><kaputt>", xml_path)

    assert xml_path.read_text(encoding="utf-8") == before


def test_empty_overwrite_guard_schuetzt_bestehende_xml(tmp_path: Path, monkeypatch):
    """Bestehende XML mit 3 Tracks wird bei 0-Track-Export geschützt (guard=True -> None, guard=False -> überschrieben)."""
    cfg = _cfg(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    xml_path = Path(cfg["rekordbox"]["xml_path"])

    three = [
        _inbox_track(inbox / f"[{i}] Track {i}.mp3", title=f"Track {i}")
        for i in (1, 2, 3)
    ]
    monkeypatch.setattr(rb, "scan_inbox", lambda _inb: three)
    assert rb.write_rekordbox_xml(cfg) == xml_path
    assert ET.parse(xml_path).getroot().find("COLLECTION").get("Entries") == "3"

    # Simuliere leere / ungemountete Inbox -> Guard greift, write_rekordbox_xml gibt None zurück.
    monkeypatch.setattr(rb, "scan_inbox", lambda _inb: [])
    assert rb.write_rekordbox_xml(cfg) is None
    assert ET.parse(xml_path).getroot().find("COLLECTION").get("Entries") == "3"

    # Mit guard=False wird bewusst überschrieben.
    cfg_noguard = _cfg(tmp_path, xml_guard_empty_overwrite=False)
    assert rb.write_rekordbox_xml(cfg_noguard) == xml_path
    assert ET.parse(xml_path).getroot().find("COLLECTION").get("Entries") == "0"


def test_phrase_align_plus_phrase_warning_erzeugt_warn_cue(tmp_path: Path):
    """phrase_align_cues=True + phrase_warning=True: Off-Phrase-Drop erzeugt roten Warn-Memory-Cue."""
    # Bei 150 BPM dauert 1 Beat 0.4s, 16 Beats = 6.4s.
    # first_kick_s = 1.0 -> Phrasengitter bei 7.4s, 13.8s, 20.2s, ...
    # drop_s = 15.8s liegt 2.0s (5 Beats) neben 13.8s -> deutlich off-phrase!
    track = _inbox_track(
        tmp_path / "[10] OffPhrase.mp3",
        bpm=150.0,
        first_kick_s=1.0,
        drop_s=15.8,
    )
    xml_str = rb.build_xml(
        [track],
        {str(tmp_path): "Z:/Inbox"},
        phrase_align_cues=True,
        phrase_warning=True,
        memory_cues=True,
        hot_cues=True,
    )
    root = ET.fromstring(xml_str)
    marks = root.findall(".//TRACK/POSITION_MARK")
    warn_marks = [m for m in marks if m.get("Name") == "⚠️ Off-Phrase"]
    assert len(warn_marks) == 1
    assert warn_marks[0].get("Num") == "-1"
    assert (warn_marks[0].get("Red"), warn_marks[0].get("Green"), warn_marks[0].get("Blue")) == (
        "255", "0", "0"
    )
    assert float(warn_marks[0].get("Start")) == pytest.approx(15.8, abs=0.001)


def test_stable_track_ids_konstant_bei_umsortierung(tmp_path: Path):
    """stable_track_ids=True liefert identische TrackIDs unabhängig von Reihenfolge oder neuen Tracks."""
    t1 = _inbox_track(tmp_path / "[12345] Alpha.mp3", title="Alpha")
    t2 = _inbox_track(tmp_path / "Beta ohne ID.mp3", title="Beta")
    t3 = _inbox_track(tmp_path / "[99999] Gamma.mp3", title="Gamma")
    pmap = {str(tmp_path): "Z:/Inbox"}

    xml_a = rb.build_xml([t1, t2], pmap, stable_track_ids=True)
    xml_b = rb.build_xml([t3, t2, t1], pmap, stable_track_ids=True)

    ids_a = {
        tr.get("Name"): tr.get("TrackID")
        for tr in ET.fromstring(xml_a).findall("./COLLECTION/TRACK")
    }
    ids_b = {
        tr.get("Name"): tr.get("TrackID")
        for tr in ET.fromstring(xml_b).findall("./COLLECTION/TRACK")
    }
    assert ids_a["Alpha"] == "12345"
    assert ids_a["Alpha"] == ids_b["Alpha"]
    assert ids_a["Beta"] == ids_b["Beta"]
    assert ids_b["Gamma"] == "99999"
    assert len(set(ids_b.values())) == 3


def test_merge_rekordbox_xml_erhaelt_fremd_playlists_und_tracks(tmp_path: Path):
    """merge_rekordbox_xml behält Fremd-Playlist 'Mein Set' + Track und aktualisiert 'sc-digger'."""
    pmap = {str(tmp_path): "Z:/Inbox"}
    existing_xml = """<?xml version="1.0" encoding="UTF-8"?>
<DJ_PLAYLISTS Version="1.0.0">
  <PRODUCT Name="rekordbox" Version="6.0.0" Company="Pioneer DJ"/>
  <COLLECTION Entries="2">
    <TRACK TrackID="1" Name="Fremd Track" Artist="DJ X" Genre="Techno" Kind="MP3 File" Size="100" TotalTime="200" DateAdded="2026-09-01" Comments="" Tonality="5A" Location="file://localhost/Z:/Collection/Fremd.mp3"/>
    <TRACK TrackID="2" Name="Alter SC Track" Artist="Old" Genre="Schranz" Kind="MP3 File" Size="100" TotalTime="200" DateAdded="2026-09-01" Comments="" Tonality="6A" Location="file://localhost/Z:/Inbox/[1] Alt.mp3"/>
  </COLLECTION>
  <PLAYLISTS>
    <NODE Type="0" Name="ROOT" Count="2">
      <NODE Type="1" Name="Mein Set" KeyType="0" Entries="1">
        <TRACK Key="1"/>
      </NODE>
      <NODE Type="0" Name="sc-digger" Count="1">
        <NODE Name="KW 36/2026" Type="1" KeyType="0" Entries="1">
          <TRACK Key="2"/>
        </NODE>
      </NODE>
    </NODE>
  </PLAYLISTS>
</DJ_PLAYLISTS>"""

    new_xml = rb.build_xml(
        [_inbox_track(tmp_path / "[77] Neu.mp3", title="Neuer SC Track")],
        pmap,
    )
    merged = rb.merge_rekordbox_xml(new_xml, existing_xml)
    root = ET.fromstring(merged)

    coll = root.find("COLLECTION")
    coll_tracks = {tr.get("TrackID"): tr for tr in coll.findall("TRACK")}
    assert coll.get("Entries") == str(len(coll_tracks)) == "2"
    names = {tr.get("Name") for tr in coll_tracks.values()}
    assert names == {"Neuer SC Track", "Fremd Track"}

    top = root.find("PLAYLISTS/NODE[@Name='ROOT']")
    assert top.get("Count") == "2"
    top_names = [n.get("Name") for n in top.findall("NODE")]
    assert "Mein Set" in top_names
    assert "sc-digger" in top_names

    # Alle Keys in allen Playlists referenzieren gültige TrackIDs in COLLECTION.
    for ref in root.findall(".//PLAYLISTS//TRACK"):
        assert ref.get("Key") in coll_tracks

    # Roundtrip über parse_rekordbox_xml funktioniert.
    parsed = rb.parse_rekordbox_xml(merged, pmap)
    assert {p.name for p in parsed} == {"Neuer SC Track", "Fremd Track"}


def test_finish_file_schreibt_drop2_und_outro_gebündelt_und_scan_inbox_liest_outro(
    tmp_path: Path, monkeypatch
):
    """finish_file extrahiert drop2_s + outro_s, schreibt alle Cues gebündelt und scan_inbox liest outro_s."""
    cfg = _cfg(tmp_path)
    inbox = Path(cfg["download"]["inbox_dir"])
    cfg.raw["organize"]["enabled"] = False
    cfg.raw["organize"]["write_tags"] = True
    cfg.raw["rekordbox"]["cues_phrase_align"] = False

    audio = _make_wav(inbox / "[555] Structure Test.wav")
    t = Track(
        id=555,
        title="Structure Test",
        url="https://soundcloud.com/test/structure",
        artist="Tester",
        artist_url="",
        created_at="",
        duration_ms=240000,
        genre="Schranz",
        tags=[],
        description="",
        bpm=150.0,
        plays=0,
        likes=0,
        reposts=0,
        comments=0,
        downloadable=True,
        has_downloads_left=True,
        purchase_url=None,
        purchase_title=None,
    )
    t.quality_report = {"ok": True, "clipped": False, "bitrate_kbps": 1411.0, "ext": "wav"}

    segs = [
        Segment("intro", 0.0, 8.0),
        Segment("breakdown", 32.0, 48.0),
        Segment("main", 48.0, 112.0),
        Segment("breakdown", 112.0, 128.0),
        Segment("main", 128.0, 192.0),
        Segment("outro", 192.0, 224.0),
    ]

    write_calls: list[dict] = []
    orig_write_cue_tags = m.write_cue_tags

    def spy_write_cue_tags(path, **kwargs):
        write_calls.append(kwargs)
        return orig_write_cue_tags(path, **kwargs)

    monkeypatch.setattr(m, "finalize_quality", lambda trk, p, inb, c: p)
    monkeypatch.setattr(m, "analyze_track", lambda p: {"bpm": 150.0, "key_camelot": "6A", "key_name": "Gm"})
    monkeypatch.setattr(m, "analyze_track_structure", lambda p: (8.0, segs))
    monkeypatch.setattr(m, "write_cue_tags", spy_write_cue_tags)

    out_path = m.finish_file(t, audio, inbox, cfg)
    assert out_path == audio
    assert len(write_calls) == 1
    assert write_calls[0]["first_kick_s"] == pytest.approx(8.0)
    assert write_calls[0]["breakdown_s"] == pytest.approx(32.0)
    assert write_calls[0]["drop_s"] == pytest.approx(48.0)
    assert write_calls[0]["drop2_s"] == pytest.approx(128.0)
    assert write_calls[0]["outro_s"] == pytest.approx(192.0)

    assert cues.read_drop2_tag(out_path) == pytest.approx(128.0, abs=0.001)
    assert cues.read_outro_tag(out_path) == pytest.approx(192.0, abs=0.001)

    scanned = rb.scan_inbox(inbox)
    assert len(scanned) == 1
    assert scanned[0].drop2_s == pytest.approx(128.0, abs=0.001)
    assert scanned[0].outro_s == pytest.approx(192.0, abs=0.001)


def test_enrich_tracks_from_db_ergaenzt_fehlende_cues_ohne_ueberschreiben(tmp_path: Path):
    """enrich_tracks_from_db ergänzt fehlende Cues/LUFS aus TrackDB und lässt vorhandene Tags intakt."""
    db_path = tmp_path / "tracks.sqlite"
    audio = tmp_path / "[1] DB.mp3"
    audio.write_bytes(b"\x00")

    with TrackDB(db_path) as db:
        db.upsert_track(TrackRecord(
            path=str(audio),
            mtime=1.0,
            size=1,
            status=TrackStatus.INBOX,
            quality_status=QualityStatus.OK,
            lufs=-8.2,
            rb_cues=json.dumps([
                {"name": "First Kick", "time": 2.0},
                {"name": "Drop", "time": 34.0},
                {"name": "Drop 2", "time": 110.0},
                {"name": "Break (Groove)", "time": 20.0},
                {"name": "Outro", "time": 180.0},
            ]),
        ))

    track = _inbox_track(audio, first_kick_s=2.5, drop_s=None, drop2_s=None, breakdown_s=None, outro_s=None)
    rb.enrich_tracks_from_db([track], db_path)

    assert track.first_kick_s == pytest.approx(2.5)  # Vorhandener Datei-Tag bleibt!
    assert track.drop_s == pytest.approx(34.0)
    assert track.drop2_s == pytest.approx(110.0)
    assert track.breakdown_s == pytest.approx(20.0)
    assert track.breakdown_kind == "groove"
    assert track.outro_s == pytest.approx(180.0)
    assert track.lufs == pytest.approx(-8.2)


def test_audit_export_collection_xml_nutzt_gemeinsamen_builder(tmp_path: Path, monkeypatch):
    """audit.export_collection_xml erzeugt gültige Sammlungs-XML über build_xml_with_options + write_xml_atomic."""
    db_path = tmp_path / "tracks.sqlite"
    audio = tmp_path / "Archive" / "Track.mp3"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"\x00")
    xml_out = tmp_path / "collection.xml"

    with TrackDB(db_path) as db:
        db.upsert_track(TrackRecord(
            path=str(audio),
            mtime=1.0,
            size=10,
            bpm=150.0,
            key_camelot="6A",
            status=TrackStatus.ARCHIVE,
            quality_status=QualityStatus.OK,
        ))
        count = audit.export_collection_xml(db, xml_out, {str(tmp_path): "Z:/Music"})

    assert count == 1
    root = ET.parse(xml_out).getroot()
    assert root.find("COLLECTION").get("Entries") == "1"


def test_schema_validate_config_fuer_config_yaml_gruen():
    """config.yaml inkl. der 5 neuen rekordbox-Felder besteht schema.validate_config ohne Fehler."""
    cfg = Config.load(ROOT / "config.yaml")
    problems = schema.validate_config(cfg.raw)
    assert [p for p in problems if p.level == "error"] == []
