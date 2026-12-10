"""Integrationstests: Synthetische WAV -> Cue-Analyzer -> Rekordbox-XML-Writer + CLI & Schema."""
from __future__ import annotations

import wave
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import yaml

from sc_digger.main import run_auto_cues
from sc_digger.models import Config
from sc_digger.rekordbox_xml import main as rb_xml_main, to_rekordbox_location
from sc_digger.schema import validate_config
from tests.test_cue_analyzer import _synth_schranz_track

ROOT = Path(__file__).resolve().parents[1]


def _save_wav(path: Path, audio: np.ndarray, sr: int = 22050) -> Path:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_xml(xml_path: Path, audio_path: Path, path_map: dict[str, str]) -> Path:
    loc = to_rekordbox_location(audio_path, path_map=path_map)
    xml_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<DJ_PLAYLISTS Version="1.0.0">\n'
        '  <PRODUCT Name="rekordbox" Version="6.0.0" Company="Pioneer DJ"/>\n'
        '  <COLLECTION Entries="1">\n'
        f'    <TRACK TrackID="1" Name="Schranz Test" Location="{loc}">\n'
        '      <POSITION_MARK Name="Manual Hot A" Type="0" Start="2.500" Num="0" Red="255" Green="255" Blue="255"/>\n'
        "    </TRACK>\n"
        "  </COLLECTION>\n"
        '  <PLAYLISTS><NODE Type="0" Name="ROOT" Count="0"/></PLAYLISTS>\n'
        "</DJ_PLAYLISTS>\n",
        encoding="utf-8",
    )
    return xml_path


def test_end_to_end_cli_dry_run_write_and_idempotency(tmp_path, capsys):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    wav_path = _save_wav(
        inbox / "schranz_158.wav",
        _synth_schranz_track(bpm=158.0, n_bars=40, buildup_range=(8, 16), outro_start=32),
    )
    path_map = {str(inbox): "Z:/Highres/_sc-digger-inbox"}
    xml_path = _make_xml(tmp_path / "sc-digger.xml", wav_path, path_map=path_map)
    before_bytes = xml_path.read_bytes()

    # Minimale Test-Config basierend auf ausgelieferter config.yaml
    cfg_raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    cfg_raw["download"]["inbox_dir"] = str(inbox)
    cfg_raw["download"]["collection_dir"] = str(tmp_path / "Schranz")
    cfg_raw["rekordbox"]["xml_path"] = str(xml_path)
    cfg_raw["rekordbox"]["path_map"] = path_map
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.safe_dump(cfg_raw), encoding="utf-8")

    # 1. Dry-Run verändert nichts und legt kein Backup an
    rc_dry = rb_xml_main(["--xml", str(xml_path), "--config", str(cfg_file), "--dry-run", str(inbox)])
    assert rc_dry == 0
    assert "[DRY-RUN]" in capsys.readouterr().out
    assert xml_path.read_bytes() == before_bytes
    assert not (tmp_path / "sc-digger.xml.bak").exists()

    # 2. Echter Lauf schreibt Auto-Cues + Backup und schützt Manual Hot A (Pad 0)
    rc_write = rb_xml_main(["--xml", str(xml_path), "--config", str(cfg_file), str(inbox)])
    assert rc_write == 0
    out_write = capsys.readouterr().out
    assert "1 Tracks gematcht" in out_write
    assert (tmp_path / "sc-digger.xml.bak").read_bytes() == before_bytes

    root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
    marks = [dict(m.attrib) for m in root.findall(".//TRACK/POSITION_MARK")]
    assert any(m["Name"] == "Manual Hot A" and m["Num"] == "0" for m in marks)
    assert any(m["Name"] == "[Auto] Drop" and m["Num"] != "0" for m in marks)
    assert any(m["Name"] == "[Auto] Build-up" for m in marks)
    assert any(m["Name"] == "[Auto] Intro" for m in marks)
    assert any(m["Name"] == "[Auto] Outro" for m in marks)

    after_first_write = xml_path.read_bytes()

    # 3. Zweiter Lauf über main.run_auto_cues ist 100 % idempotent
    cfg = Config.load(cfg_file)
    report = run_auto_cues(cfg, dry_run=False)
    assert report.tracks_matched == 1
    assert report.manual_cues_preserved == 1
    assert report.auto_cues_removed == report.auto_cues_written
    assert xml_path.read_bytes() == after_first_write


def test_schema_validates_new_cues_config_keys():
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert validate_config(raw) == []

    bad_bars = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    bad_bars["cues"]["quantize_bars"] = 6
    assert any(p.path == "cues.quantize_bars" and p.level == "error" for p in validate_config(bad_bars))

    bad_color = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    bad_color["cues"]["colors"]["drop"] = "rot"
    assert any(p.path == "cues.colors.drop" and p.level == "error" for p in validate_config(bad_color))

    bad_prefix = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    bad_prefix["cues"]["auto_prefix"] = "   "
    assert any(p.path == "cues.auto_prefix" and p.level == "error" for p in validate_config(bad_prefix))

    bad_bpm = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    bad_bpm["cues"]["bpm_min"] = 175
    bad_bpm["cues"]["bpm_max"] = 170
    assert any(p.path == "cues.bpm_min" and p.level == "error" for p in validate_config(bad_bpm))
