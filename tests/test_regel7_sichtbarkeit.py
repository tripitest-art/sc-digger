"""Regel 7 („nicht still scheitern“): Fehler müssen sichtbar werden.

Drei Stellen aus dem #796-Review, die einen Fehler nur als Log-Zeile oder gar nicht zeigten:

- ``web/routes/jobs.py``: schlug ``apply_embedding_result`` fehl, antwortete die Route trotzdem
  nur mit ``{"ok": true}`` — der Worker erfuhr nichts, der Vektor fehlte stillschweigend.
- ``audit.py``: eine gescheiterte Strukturanalyse hinterließ ``breakdown_ratio=None``, was von
  „kein Breakdown erkannt“ nicht zu unterscheiden war.
- ``soundcloud.py``: Tracks mit unlesbarem ``created_at`` fielen ohne jede Meldung heraus,
  gleich behandelt wie „zu alt“.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from sc_digger import audit
from sc_digger.db import JobType, QualityStatus, TrackDB, TrackRecord
from sc_digger.models import Config
from sc_digger.soundcloud import SoundCloudClient
from sc_digger.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "geheim-regel7"
AUTH = ("sc", PASSWORD)


def make_cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    return cfg


# ------------------------------------------------------------------ jobs.py: Complete-Route

def _embedding_job(tmp_path: Path) -> int:
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        track = db.upsert_track(TrackRecord(path="audio/test.wav", mtime=1.0, size=100))
        job = db.enqueue_job(int(track.id or 0), JobType.EMBEDDING, payload={"typ": "embedding"})
        return int(job.id or 0)


def test_complete_meldet_verworfenes_embedding(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """Ein ungültiges Embedding-Ergebnis wird gemeldet, nicht verschluckt."""
    job_id = _embedding_job(tmp_path)
    client = TestClient(create_app(make_cfg(tmp_path), password=PASSWORD))

    with caplog.at_level(logging.ERROR, logger="sc_digger.web.routes.jobs"):
        r = client.post(
            f"/api/jobs/{job_id}/complete",
            json={"status": "completed", "result": {"model": "", "vector": []}},
            auth=AUTH,
        )

    assert r.status_code == 200
    daten = r.json()
    assert daten["ok"] is True
    assert daten["embedding_applied"] is False
    assert "warning" in daten
    assert any(e.levelno == logging.ERROR and str(job_id) in e.getMessage() for e in caplog.records)

    # Der Job selbst gilt als fertig — der Worker soll nicht ewig nachliefern.
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        job = db.get_job_by_id(job_id)
        assert job is not None
        assert str(job.status) in ("completed", "JobStatus.COMPLETED")


def test_complete_loggt_ausnahme_mit_stacktrace(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """Wirft die Übernahme, steht der Fehler als ERROR im Log und in der Antwort."""
    job_id = _embedding_job(tmp_path)
    client = TestClient(create_app(make_cfg(tmp_path), password=PASSWORD))

    with patch("sc_digger.web.routes.jobs.apply_embedding_result", side_effect=RuntimeError("kaputt")), \
         caplog.at_level(logging.ERROR, logger="sc_digger.web.routes.jobs"):
        r = client.post(
            f"/api/jobs/{job_id}/complete",
            json={"status": "completed", "result": {"model": "m", "vector": [0.1]}},
            auth=AUTH,
        )

    assert r.status_code == 200
    assert r.json()["embedding_applied"] is False
    assert r.json()["warning"] == "Embedding-Ergebnis wurde nicht übernommen"
    fehler = [e for e in caplog.records if e.levelno == logging.ERROR]
    assert fehler, "Ausnahme muss als ERROR geloggt werden"
    assert fehler[0].exc_info is not None, "Stacktrace darf nicht verloren gehen"


def test_complete_behandelt_none_rueckgabe_als_fehlschlag(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    """Liefert `apply_embedding_result` etwas anderes als True, gilt das als nicht übernommen."""
    job_id = _embedding_job(tmp_path)
    client = TestClient(create_app(make_cfg(tmp_path), password=PASSWORD))

    with patch("sc_digger.web.routes.jobs.apply_embedding_result", return_value=None), \
         caplog.at_level(logging.ERROR, logger="sc_digger.web.routes.jobs"):
        r = client.post(
            f"/api/jobs/{job_id}/complete",
            json={"status": "completed", "result": {"model": "m", "vector": [0.1]}},
            auth=AUTH,
        )

    assert r.status_code == 200
    assert r.json()["embedding_applied"] is False
    assert "warning" in r.json()
    assert any(e.levelno == logging.ERROR for e in caplog.records)


def test_complete_ohne_embedding_job_bleibt_schlank(tmp_path: Path):
    """Nicht-Embedding-Jobs antworten wie bisher, ohne Zusatzfelder."""
    with TrackDB(tmp_path / "tracks.sqlite") as db:
        track = db.upsert_track(TrackRecord(path="audio/test.wav", mtime=1.0, size=100))
        job_id = int(db.enqueue_job(int(track.id or 0), JobType.CUES, payload={}).id or 0)
    client = TestClient(create_app(make_cfg(tmp_path), password=PASSWORD))

    r = client.post(f"/api/jobs/{job_id}/complete", json={"status": "completed", "result": {}}, auth=AUTH)

    assert r.status_code == 200
    assert r.json() == {"ok": True}


# ------------------------------------------------------------------- audit.py: Strukturfehler

def _audit_mit_strukturfehler(tmp_path: Path) -> audit.AuditSummary:
    sammlung = tmp_path / "collection"
    sammlung.mkdir()
    (sammlung / "fake.mp3").write_bytes(b"123")
    cfg = make_cfg(tmp_path)
    with TrackDB(cfg["state"]["track_db_path"]) as db, \
         patch("sc_digger.audit.check_file", return_value={"quality_status": QualityStatus.OK, "ext": "mp3", "reason": "ok"}), \
         patch("sc_digger.audit.analyze_track", return_value={"bpm": 150.0, "key_camelot": "8A", "key_name": "Am"}), \
         patch("sc_digger.audit.find_first_kick", side_effect=RuntimeError("bad audio")):
        return audit.audit_collection(sammlung, cfg, db, analyze_structure=True)


def test_audit_merkt_gescheiterte_strukturanalyse(tmp_path: Path):
    """`structure_error` unterscheidet „gescheitert“ von „kein Breakdown erkannt“."""
    summary = _audit_mit_strukturfehler(tmp_path)

    assert len(summary.results) == 1
    res = summary.results[0]
    assert res.breakdown_ratio is None
    assert res.structure_error == "RuntimeError: bad audio"
    assert summary.structure_failed == 1


def test_audit_report_zeigt_strukturwarnung(tmp_path: Path):
    """Der HTML-Report nennt die Fehlschläge, damit ein Lauf nicht sauber aussieht."""
    summary = _audit_mit_strukturfehler(tmp_path)

    ohne = audit.generate_html_report(audit.AuditSummary(total_files=0, results=[]), tmp_path)
    mit = audit.generate_html_report(summary, tmp_path)

    assert "Strukturanalyse" not in ohne
    assert "Strukturanalyse bei 1 Track(s) fehlgeschlagen" in mit


# --------------------------------------------------------------- soundcloud.py: created_at

def _raw(track_id: int, created_at: str, titel: str) -> dict:
    return {
        "kind": "track",
        "id": track_id,
        "title": titel,
        "created_at": created_at,
        "user": {"username": "wer", "permalink_url": "https://soundcloud.com/wer"},
    }


def test_search_tag_warnt_bei_unlesbarem_created_at(caplog: pytest.LogCaptureFixture):
    """Unlesbares Datum wird gezählt und gemeldet, „zu alt“ dagegen still verworfen."""
    jetzt = datetime.now(timezone.utc)
    frisch = (jetzt - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    alt = (jetzt - timedelta(days=400)).isoformat().replace("+00:00", "Z")
    roh = [_raw(1, frisch, "frisch"), _raw(2, alt, "alt"), _raw(3, "kaputt", "unlesbar")]

    client = SoundCloudClient()
    with patch.object(client, "_paginate", return_value=roh), \
         caplog.at_level(logging.WARNING, logger="sc_digger.soundcloud"):
        tracks = client.search_tag("schranz", max_age_days=30, limit=10)

    assert [t.id for t in tracks] == [1]
    warnungen = [e for e in caplog.records if e.levelno == logging.WARNING]
    assert warnungen, "Verworfene Tracks müssen gemeldet werden"
    text = warnungen[0].getMessage()
    assert "1 Track(s)" in text and "kaputt" in text


def test_user_uploads_warnt_bei_unlesbarem_created_at(caplog: pytest.LogCaptureFixture):
    """Gleiches Verhalten beim Profil-Abruf."""
    jetzt = datetime.now(timezone.utc)
    frisch = (jetzt - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    roh = [_raw(1, frisch, "frisch"), _raw(2, "", "ohne datum")]

    client = SoundCloudClient()
    with patch.object(client, "_get", return_value={"id": 4711}), \
         patch.object(client, "_paginate", return_value=roh), \
         caplog.at_level(logging.WARNING, logger="sc_digger.soundcloud"):
        tracks = client.user_uploads("https://soundcloud.com/wer", max_age_days=30)

    assert [t.id for t in tracks] == [1]
    assert any("ohne lesbares created_at" in e.getMessage() for e in caplog.records)
