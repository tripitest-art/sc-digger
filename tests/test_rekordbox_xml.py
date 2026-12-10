"""Unit-Tests für den idempotenten Rekordbox-XML-Writer (sc_digger/rekordbox_xml.py)."""
from __future__ import annotations

import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from sc_digger.cue_analyzer import CuePoint
from sc_digger.rekordbox_xml import (
    RekordboxXmlConfig,
    TrackCueUpdate,
    normalize_location_key,
    parse_rgb_color,
    to_rekordbox_location,
    update_rekordbox_xml,
    validate_rekordbox_xml,
)


def _sample_cues(offset: float = 0.0) -> tuple[CuePoint, ...]:
    return (
        CuePoint("intro", "Intro", 0.0 + offset, 0.0 + offset, 0, 0.90),
        CuePoint("buildup", "Build-up", 12.152 + offset, 12.0 + offset, 8, 0.80),
        CuePoint("drop", "Drop", 24.304 + offset, 24.1 + offset, 16, 0.92),
        CuePoint("outro", "Outro", 48.608 + offset, 48.5 + offset, 32, 0.85),
    )


def _write_minimal_xml(path: Path, tracks_xml: str, entries: int = 1) -> Path:
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<DJ_PLAYLISTS Version="1.0.0">\n'
        '  <PRODUCT Name="rekordbox" Version="6.0.0" Company="Pioneer DJ"/>\n'
        f'  <COLLECTION Entries="{entries}">\n'
        f"{tracks_xml}\n"
        "  </COLLECTION>\n"
        "  <PLAYLISTS>\n"
        '    <NODE Type="0" Name="ROOT" Count="0"/>\n'
        "  </PLAYLISTS>\n"
        "</DJ_PLAYLISTS>\n"
    )
    path.write_text(content, encoding="utf-8")
    return path


def _marks_of(xml_path: Path, track_id: str = "1") -> list[dict[str, str]]:
    root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
    track = root.find(f".//COLLECTION/TRACK[@TrackID='{track_id}']")
    assert track is not None
    return [dict(m.attrib) for m in track.findall("POSITION_MARK")]


def test_memory_hot_and_both_modes_with_rgb_colors(tmp_path):
    loc = "file://localhost/Z:/Highres/_sc-digger-inbox/158/5A/Track.flac"
    track_xml = f'    <TRACK TrackID="1" Name="Track" Location="{loc}"/>'
    cues = _sample_cues()

    # 1. Nur Memory Cues
    xml_mem = _write_minimal_xml(tmp_path / "mem.xml", track_xml)
    cfg_mem = RekordboxXmlConfig(cue_mode="memory", backup_existing=False)
    rep_mem = update_rekordbox_xml(xml_mem, [TrackCueUpdate(loc, cues)], config=cfg_mem)
    assert rep_mem.auto_cues_written == 4
    marks_mem = _marks_of(xml_mem)
    assert len(marks_mem) == 4
    assert all(m["Num"] == "-1" and m["Type"] == "0" for m in marks_mem)
    assert [m["Name"] for m in marks_mem] == [
        "[Auto] Intro",
        "[Auto] Build-up",
        "[Auto] Drop",
        "[Auto] Outro",
    ]

    # 2. Nur Hot Cues inkl. RGB-Farbcodes
    xml_hot = _write_minimal_xml(tmp_path / "hot.xml", track_xml)
    cfg_hot = RekordboxXmlConfig(
        cue_mode="hot",
        backup_existing=False,
        colors={"intro": (1, 2, 3), "buildup": (4, 5, 6), "drop": (7, 8, 9), "outro": (10, 11, 12)},
    )
    update_rekordbox_xml(xml_hot, [TrackCueUpdate(loc, cues)], config=cfg_hot)
    marks_hot = _marks_of(xml_hot)
    assert len(marks_hot) == 4
    assert [m["Num"] for m in marks_hot] == ["0", "1", "2", "3"]
    assert (marks_hot[2]["Red"], marks_hot[2]["Green"], marks_hot[2]["Blue"]) == ("7", "8", "9")

    # 3. Beide (Hot + Memory)
    xml_both = _write_minimal_xml(tmp_path / "both.xml", track_xml)
    cfg_both = RekordboxXmlConfig(cue_mode="both", backup_existing=False)
    update_rekordbox_xml(xml_both, [TrackCueUpdate(loc, cues)], config=cfg_both)
    marks_both = _marks_of(xml_both)
    assert len(marks_both) == 8
    assert sum(1 for m in marks_both if m["Num"] == "-1") == 4
    assert sum(1 for m in marks_both if m["Num"] in {"0", "1", "2", "3"}) == 4


def test_idempotent_merge_preserves_manual_cues_and_avoids_slot_conflicts(tmp_path):
    loc = "file://localhost/Z:/Highres/_sc-digger-inbox/158/5A/Track.flac"
    track_xml = (
        f'    <TRACK TrackID="1" Name="Track" Location="{loc}">\n'
        '      <TEMPO Beginning="0.000" Bpm="158.00" Metro="4/4" Battito="1"/>\n'
        '      <POSITION_MARK Name="Manueller Start" Type="0" Start="1.000" Num="0" Red="10" Green="20" Blue="30"/>\n'
        '      <POSITION_MARK Name="Manueller Drop" Type="0" Start="24.000" Num="2" Red="40" Green="50" Blue="60"/>\n'
        '      <POSITION_MARK Name="Vocal Memory" Type="0" Start="15.000" Num="-1"/>\n'
        '      <POSITION_MARK Name="Outro Loop" Type="4" Start="55.000" End="61.000" Num="-1" Active="1"/>\n'
        "    </TRACK>"
    )
    xml_path = _write_minimal_xml(tmp_path / "merge.xml", track_xml)
    cfg = RekordboxXmlConfig(cue_mode="hot", backup_existing=False)

    # Erster Lauf: manuelle Cues + Loop bleiben, Slots 0 & 2 werden nicht überschrieben
    rep1 = update_rekordbox_xml(xml_path, [TrackCueUpdate(loc, _sample_cues())], config=cfg)
    assert rep1.tracks_matched == 1
    assert rep1.manual_cues_preserved == 4
    assert rep1.auto_cues_removed == 0
    assert rep1.auto_cues_written == 4
    assert rep1.slot_conflicts_avoided == 2

    first_pass_bytes = xml_path.read_bytes()
    marks1 = _marks_of(xml_path)
    by_name = {m["Name"]: m for m in marks1}
    assert by_name["Manueller Start"]["Num"] == "0"
    assert by_name["Manueller Drop"]["Num"] == "2"
    assert by_name["Vocal Memory"]["Num"] == "-1"
    assert by_name["Outro Loop"]["Type"] == "4" and by_name["Outro Loop"]["End"] == "61.000"
    # Auto-Hot-Cues weichen auf freie Slots aus (nicht 0 oder 2)
    auto_nums = {m["Num"] for m in marks1 if m["Name"].startswith("[Auto] ")}
    assert "0" not in auto_nums and "2" not in auto_nums
    assert len(auto_nums) == 4

    # Zweiter Lauf mit identischen Cues: exakt byte-identisch, keine Duplikate
    rep2 = update_rekordbox_xml(xml_path, [TrackCueUpdate(loc, _sample_cues())], config=cfg)
    assert rep2.manual_cues_preserved == 4
    assert rep2.auto_cues_removed == 4
    assert rep2.auto_cues_written == 4
    assert xml_path.read_bytes() == first_pass_bytes

    # Dritter Lauf mit aktualisierten Cue-Zeiten: alte Auto-Cues werden sauber ersetzt
    rep3 = update_rekordbox_xml(xml_path, [TrackCueUpdate(loc, _sample_cues(offset=0.5))], config=cfg)
    assert rep3.auto_cues_removed == 4
    assert rep3.auto_cues_written == 4
    marks3 = _marks_of(xml_path)
    assert len(marks3) == 8  # 4 manuelle + 4 aktualisierte Auto-Cues
    assert next(m for m in marks3 if m["Name"] == "[Auto] Drop")["Start"] == "24.804"


def test_all_8_manual_hot_cue_pads_occupied_falls_back_to_memory(tmp_path):
    loc = "file://localhost/Z:/Music/FullPads.flac"
    manual_pads = "\n".join(
        f'      <POSITION_MARK Name="Pad {i}" Type="0" Start="{i + 1:.3f}" Num="{i}"/>'
        for i in range(8)
    )
    track_xml = f'    <TRACK TrackID="1" Name="Full" Location="{loc}">\n{manual_pads}\n    </TRACK>'
    xml_path = _write_minimal_xml(tmp_path / "full.xml", track_xml)

    cfg = RekordboxXmlConfig(cue_mode="both", backup_existing=False)
    rep = update_rekordbox_xml(
        xml_path,
        [TrackCueUpdate(loc, (CuePoint("drop", "Drop", 24.0, 24.0, 16, 0.9),))],
        config=cfg,
    )
    assert rep.manual_cues_preserved == 8
    assert rep.slot_conflicts_avoided == 1
    # Kein doppelter Memory Cue trotz mode="both"
    marks = _marks_of(xml_path)
    auto_marks = [m for m in marks if m["Name"] == "[Auto] Drop"]
    assert len(auto_marks) == 1
    assert auto_marks[0]["Num"] == "-1"
    # Alle 8 manuellen Pads sind unangetastet
    for i in range(8):
        assert any(m["Name"] == f"Pad {i}" and m["Num"] == str(i) for m in marks)


def test_path_matching_nfc_encoding_and_path_map(tmp_path):
    # XML speichert NFC-Umlaut + Prozent-Kodierung unter Windows-Laufwerk Z:/
    xml_loc = to_rekordbox_location("Z:/Highres/_sc-digger-inbox/158/5A/Müller – Hard Track.flac")
    track_xml = f'    <TRACK TrackID="1" Name="Müller" Location="{xml_loc}"/>'
    xml_path = _write_minimal_xml(tmp_path / "paths.xml", track_xml)

    # Server-Pfad liefert Umlaut in NFD (wie SoundCloud/macOS)
    nfd_name = unicodedata.normalize("NFD", "Müller – Hard Track.flac")
    server_path = f"/music/inbox/158/5A/{nfd_name}"

    cfg = RekordboxXmlConfig(
        cue_mode="memory",
        backup_existing=False,
        path_map={"/music/inbox": "Z:/Highres/_sc-digger-inbox"},
    )
    rep = update_rekordbox_xml(
        xml_path,
        [
            TrackCueUpdate(server_path, (CuePoint("intro", "Intro", 0.0, 0.0, 0, 0.9),)),
            TrackCueUpdate("/music/inbox/unbekannt.flac", (CuePoint("intro", "Intro", 0.0, 0.0, 0, 0.9),)),
        ],
        config=cfg,
    )
    assert rep.tracks_matched == 1
    assert rep.tracks_unmatched == ("/music/inbox/unbekannt.flac",)
    assert any(m["Name"] == "[Auto] Intro" for m in _marks_of(xml_path))

    # Laufwerksbuchstaben-Normalisierung (z:\... == file://localhost/Z:/...)
    assert normalize_location_key(r"z:\Music\Track 1.wav") == normalize_location_key(
        "file://localhost/Z:/Music/Track%201.wav"
    )


def test_atomic_write_creates_backup_and_rolls_back_on_validation_error(tmp_path, monkeypatch):
    loc = "file://localhost/Z:/Music/Track.flac"
    xml_path = _write_minimal_xml(
        tmp_path / "rekordbox.xml", f'    <TRACK TrackID="1" Name="T" Location="{loc}"/>'
    )
    original_bytes = xml_path.read_bytes()

    # Normaler Lauf erzeugt Backup mit altem Inhalt
    cfg = RekordboxXmlConfig(cue_mode="memory", backup_existing=True)
    rep = update_rekordbox_xml(
        xml_path,
        [TrackCueUpdate(loc, (CuePoint("intro", "Intro", 0.0, 0.0, 0, 0.9),))],
        config=cfg,
    )
    assert rep.backup_path == tmp_path / "rekordbox.xml.bak"
    assert rep.backup_path.read_bytes() == original_bytes
    assert not list(tmp_path.glob(".*.xml.tmp"))

    # Fehler bei der Disk-Validierung vor os.replace lässt Original unbeschädigt & räumt Temp auf
    before_fail = xml_path.read_bytes()
    calls = {"n": 0}
    real_validate = validate_rekordbox_xml

    def flaky_validate(text: str) -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # zweiter Aufruf prüft die Temp-Datei auf Platte
            raise ValueError("Simulierter Disk-Validierungsfehler")
        real_validate(text)

    monkeypatch.setattr("sc_digger.rekordbox_xml.validate_rekordbox_xml", flaky_validate)
    with pytest.raises(ValueError, match="Simulierter Disk-Validierungsfehler"):
        update_rekordbox_xml(
            xml_path,
            [TrackCueUpdate(loc, (CuePoint("drop", "Drop", 16.0, 16.0, 8, 0.9),))],
            config=cfg,
        )
    assert xml_path.read_bytes() == before_fail
    assert not list(tmp_path.glob(".*.xml.tmp"))


def test_dry_run_never_modifies_disk_or_creates_backup(tmp_path):
    loc = "file://localhost/Z:/Music/Track.flac"
    xml_path = _write_minimal_xml(
        tmp_path / "dry.xml", f'    <TRACK TrackID="1" Name="T" Location="{loc}"/>'
    )
    before = xml_path.read_bytes()

    rep = update_rekordbox_xml(
        xml_path,
        [TrackCueUpdate(loc, _sample_cues())],
        config=RekordboxXmlConfig(cue_mode="both", backup_existing=True),
        dry_run=True,
    )
    assert rep.dry_run is True
    assert rep.backup_path is None
    assert rep.tracks_matched == 1
    assert rep.auto_cues_written == 8
    assert xml_path.read_bytes() == before
    assert not (tmp_path / "dry.xml.bak").exists()


def test_rule4_blocks_writing_inside_collection_dir(tmp_path):
    coll = tmp_path / "Schranz"
    coll.mkdir()
    xml_in_coll = _write_minimal_xml(
        coll / "evil.xml", '    <TRACK TrackID="1" Name="T" Location="file://localhost/a.flac"/>'
    )
    with pytest.raises(ValueError, match="Goldene Regel 4"):
        update_rekordbox_xml(xml_in_coll, [], collection_dir=coll)


def test_parse_rgb_color_and_config_backward_compatibility():
    assert parse_rgb_color("#FF00AA") == (255, 0, 170)
    assert parse_rgb_color("10, 20, 30") == (10, 20, 30)
    assert parse_rgb_color((0, 128, 255)) == (0, 128, 255)
    with pytest.raises(ValueError):
        parse_rgb_color("#GGGGGG")
    with pytest.raises(ValueError):
        parse_rgb_color("300,0,0")

    # Leere/alte Config bleibt 100 % kompatibel
    cfg = RekordboxXmlConfig.from_config({})
    assert cfg.cue_mode == "both"
    assert cfg.auto_prefix == "[Auto]"
    assert cfg.backup_existing is True
    assert cfg.colors["drop"] == (255, 0, 0)
