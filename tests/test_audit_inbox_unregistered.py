"""Tests für den Audit-Check „Inbox-Dateien ohne Zeile“.

Der Check meldet Audio-Dateien in der Inbox, für die keine Zeile in tracks existiert —
read-only, ohne Zeilen anzulegen und ohne Sammlung oder Inbox anzufassen (Goldene Regel 4).
"""
from __future__ import annotations

from pathlib import Path

from sc_digger import audit
from sc_digger.audit import (
    AuditSummary,
    find_unregistered_inbox_files,
    generate_html_report,
    run_audit,
)
from sc_digger.db import TrackDB, TrackRecord, TrackStatus
from sc_digger.models import Config


def _datei(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 100)
    return path


def _cfg(tmp_path: Path, inbox: Path | None = None) -> Config:
    cfg = Config.load(Path(__file__).resolve().parents[1] / "config.yaml")
    coll = tmp_path / "Schranz"
    coll.mkdir(exist_ok=True)
    dl = {**cfg["download"], "collection_dir": str(coll)}
    if inbox is not None:
        dl["inbox_dir"] = str(inbox)
    cfg.raw["download"] = dl
    cfg.raw["state"] = {**cfg["state"], "track_db_path": str(tmp_path / "t.sqlite")}
    return cfg


def test_grossschreibung_nicht_audio_und_sortierung(tmp_path: Path):
    inbox = tmp_path / "inbox"
    z_datei = _datei(inbox / "160-165" / "4A" / "z_track.WAV")
    a_datei = _datei(inbox / "150-155" / "1A" / "a_track.flac")
    _datei(inbox / "150-155" / "1A" / "notiz.txt")
    _datei(inbox / "cover.jpg")
    registriert = _datei(inbox / "150-155" / "1A" / "bekannt.mp3")

    with TrackDB(tmp_path / "t.sqlite") as db:
        db.upsert_track(TrackRecord(
            path=str(registriert.resolve()), mtime=1.0, size=100, status=TrackStatus.INBOX,
        ))
        ergebnis = find_unregistered_inbox_files(db, inbox)

    erwartet = sorted([str(a_datei.resolve()), str(z_datei.resolve())])
    assert ergebnis == erwartet


def test_find_unregistered_laesst_db_und_dateien_unveraendert(tmp_path: Path):
    inbox = tmp_path / "inbox"
    unreg = _datei(inbox / "neu.wav")
    reg = _datei(inbox / "da.wav")

    with TrackDB(tmp_path / "t.sqlite") as db:
        db.upsert_track(TrackRecord(
            path=str(reg.resolve()), mtime=1.0, size=100, status=TrackStatus.INBOX,
        ))
        vorher = len(db.list_tracks())

        assert find_unregistered_inbox_files(db, inbox) == [str(unreg.resolve())]
        assert len(db.list_tracks()) == vorher

    assert unreg.is_file()
    assert reg.is_file()


def test_run_audit_fuellt_inbox_unregistered_und_meldet_es(tmp_path: Path, monkeypatch, capsys):
    inbox = tmp_path / "inbox"
    cfg = _cfg(tmp_path, inbox=inbox)
    unreg = _datei(inbox / "160-165" / "4A" / "ohne.wav")
    reg = _datei(inbox / "160-165" / "4A" / "mit.wav")
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        db.upsert_track(TrackRecord(
            path=str(reg.resolve()), mtime=1.0, size=100, status=TrackStatus.INBOX,
        ))

    monkeypatch.setattr(audit, "audit_collection", lambda *a, **k: AuditSummary())
    monkeypatch.setattr(audit, "fill_fingerprints", lambda *a, **k: (0, 0))

    summary = run_audit(cfg, path=cfg["download"]["collection_dir"])

    assert summary.inbox_unregistered == [str(unreg.resolve())]
    ausgabe = capsys.readouterr().out
    assert "🗂️  INBOX-DATEIEN OHNE ZEILE: 1" in ausgabe
    assert f" - {unreg.resolve()}" in ausgabe
    assert str(reg.resolve()) not in ausgabe


def test_run_audit_meldet_auch_null_unregistered(tmp_path: Path, monkeypatch, capsys):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    cfg = _cfg(tmp_path, inbox=inbox)

    monkeypatch.setattr(audit, "audit_collection", lambda *a, **k: AuditSummary())
    monkeypatch.setattr(audit, "fill_fingerprints", lambda *a, **k: (0, 0))

    summary = run_audit(cfg, path=cfg["download"]["collection_dir"])

    assert summary.inbox_unregistered == []
    assert "🗂️  INBOX-DATEIEN OHNE ZEILE: 0" in capsys.readouterr().out


def test_html_report_listet_unregistered_inbox_dateien():
    summary = AuditSummary(inbox_unregistered=["/music/inbox/160-165/4A/<neu>.wav"])
    html_text = generate_html_report(summary, "/music/Schranz")

    assert "🗂️ Inbox-Dateien ohne Zeile: 1" in html_text
    assert "/music/inbox/160-165/4A/&lt;neu&gt;.wav" in html_text
    assert html_text.index("Inbox-Dateien ohne Zeile") < html_text.index("<table>")


def test_html_report_meldet_null_unregistered():
    html_text = generate_html_report(AuditSummary(), "/music/Schranz")

    assert "🗂️ Inbox-Dateien ohne Zeile: 0" in html_text
