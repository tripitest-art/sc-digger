"""Tests für den Audit-Check „Inbox-Zeilen ohne Datei".

Der Check meldet Inbox-Zeilen, deren Datei auf der Platte fehlt — read-only, ohne die
Zeile zu markieren und ohne Sammlung oder Inbox anzufassen (Goldene Regel 4).
"""
from __future__ import annotations

from pathlib import Path

from sc_digger import audit
from sc_digger.audit import (
    AuditSummary,
    find_missing_inbox_tracks,
    generate_html_report,
    run_audit,
)
from sc_digger.db import TrackDB, TrackRecord, TrackStatus
from sc_digger.models import Config


def _rec(db: TrackDB, path: Path, status: str = TrackStatus.INBOX) -> TrackRecord:
    return db.upsert_track(TrackRecord(
        path=str(path), mtime=1.0, size=100, status=status,
    ))


def _datei(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 100)
    return path


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(Path(__file__).resolve().parents[1] / "config.yaml")
    coll = tmp_path / "Schranz"
    coll.mkdir()
    cfg.raw["download"] = {**cfg["download"], "collection_dir": str(coll)}
    cfg.raw["state"] = {**cfg["state"], "track_db_path": str(tmp_path / "t.sqlite")}
    return cfg


def test_find_missing_inbox_tracks_liefert_nur_fehlende_inbox_dateien(tmp_path):
    vorhanden = _datei(tmp_path / "inbox" / "160-165" / "4A" / "da.wav")
    fehlt = tmp_path / "inbox" / "160-165" / "4A" / "weg.wav"
    ordner = tmp_path / "inbox" / "kein-file.wav"
    ordner.mkdir(parents=True)
    _datei(tmp_path / "Schranz" / "a.wav")

    with TrackDB(tmp_path / "t.sqlite") as db:
        _rec(db, vorhanden)
        _rec(db, fehlt)
        _rec(db, ordner)
        # Archiv-Zeile ohne Datei gehört nicht in diesen Check (nur Inbox).
        _rec(db, tmp_path / "Schranz" / "verschwunden.wav", status=TrackStatus.ARCHIVE)

        fehlende = find_missing_inbox_tracks(db)

    assert sorted(r.path for r in fehlende) == sorted([str(fehlt), str(ordner)])
    assert all(
        (r.status.value if hasattr(r.status, "value") else r.status) == TrackStatus.INBOX.value
        for r in fehlende
    )


def test_find_missing_inbox_tracks_laesst_zeilen_und_dateien_unveraendert(tmp_path):
    vorhanden = _datei(tmp_path / "inbox" / "da.wav")
    fehlt = tmp_path / "inbox" / "weg.wav"

    with TrackDB(tmp_path / "t.sqlite") as db:
        rec = _rec(db, fehlt)
        assert rec.id is not None
        db.mark_adopted(rec.id, "2026-01-01 00:00:00")
        vorher = dict(db.get_track_by_id(rec.id).__dict__)

        assert [r.id for r in find_missing_inbox_tracks(db)] == [rec.id]

        nachher = dict(db.get_track_by_id(rec.id).__dict__)

    assert nachher == vorher
    assert not fehlt.exists()
    assert vorhanden.is_file()


def test_run_audit_fuellt_inbox_missing_und_meldet_es(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    fehlt = tmp_path / "inbox" / "160-165" / "4A" / "weg.wav"
    vorhanden = _datei(tmp_path / "inbox" / "160-165" / "4A" / "da.wav")
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _rec(db, fehlt)
        _rec(db, vorhanden)

    monkeypatch.setattr(audit, "audit_collection", lambda *a, **k: AuditSummary())
    monkeypatch.setattr(audit, "fill_fingerprints", lambda *a, **k: (0, 0))

    summary = run_audit(cfg, path=cfg["download"]["collection_dir"])

    assert summary.inbox_missing == [str(fehlt)]
    ausgabe = capsys.readouterr().out
    assert "INBOX-ZEILEN OHNE DATEI: 1" in ausgabe
    assert str(fehlt) in ausgabe
    assert str(vorhanden) not in ausgabe


def test_run_audit_meldet_auch_null_treffer(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    vorhanden = _datei(tmp_path / "inbox" / "da.wav")
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _rec(db, vorhanden)

    monkeypatch.setattr(audit, "audit_collection", lambda *a, **k: AuditSummary())
    monkeypatch.setattr(audit, "fill_fingerprints", lambda *a, **k: (0, 0))

    summary = run_audit(cfg, path=cfg["download"]["collection_dir"])

    assert summary.inbox_missing == []
    assert "INBOX-ZEILEN OHNE DATEI: 0" in capsys.readouterr().out


def test_run_audit_schreibt_den_html_report_mit_fehlender_zeile(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    fehlt = tmp_path / "inbox" / "160-165" / "4A" / "weg.wav"
    with TrackDB(cfg["state"]["track_db_path"]) as db:
        _rec(db, fehlt)

    monkeypatch.setattr(audit, "audit_collection", lambda *a, **k: AuditSummary())
    monkeypatch.setattr(audit, "fill_fingerprints", lambda *a, **k: (0, 0))

    report = tmp_path / "report.html"
    run_audit(cfg, path=cfg["download"]["collection_dir"], report_path=report)

    html_text = report.read_text(encoding="utf-8")
    assert "Inbox-Zeilen ohne Datei: 1" in html_text
    assert str(fehlt) in html_text


def test_html_report_listet_fehlende_inbox_zeilen():
    summary = AuditSummary(inbox_missing=["/music/inbox/160-165/4A/<weg>.wav"])
    html_text = generate_html_report(summary, "/music/Schranz")

    assert "Inbox-Zeilen ohne Datei: 1" in html_text
    assert "/music/inbox/160-165/4A/&lt;weg&gt;.wav" in html_text
    assert html_text.index("Inbox-Zeilen ohne Datei") < html_text.index("<table>")


def test_html_report_meldet_null_treffer():
    html_text = generate_html_report(AuditSummary(), "/music/Schranz")

    assert "Inbox-Zeilen ohne Datei: 0" in html_text
