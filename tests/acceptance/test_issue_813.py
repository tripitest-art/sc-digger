from pathlib import Path

from sc_digger.audit import find_unregistered_inbox_files
from sc_digger.db import TrackDB, TrackRecord


def _db(tmp_path: Path, pfade: list[str]) -> TrackDB:
    db = TrackDB(tmp_path / "tracks.sqlite")
    for pfad in pfade:
        db.upsert_track(TrackRecord(path=pfad, mtime=1.0, size=1))
    return db


def test_datei_ohne_zeile_wird_gemeldet(tmp_path: Path):
    inbox = tmp_path / "inbox"
    ordner = inbox / "150-155" / "4A"
    ordner.mkdir(parents=True)
    mit_zeile = ordner / "mit.wav"
    ohne_zeile = ordner / "ohne.wav"
    for datei in (mit_zeile, ohne_zeile):
        datei.write_bytes(b"x")
    with _db(tmp_path, [str(mit_zeile.resolve())]) as db:
        assert find_unregistered_inbox_files(db, inbox) == [str(ohne_zeile.resolve())]


def test_unterstrich_ordner_zaehlen_nicht(tmp_path: Path):
    inbox = tmp_path / "inbox"
    for unter in ("_rejected", "_eingang"):
        (inbox / unter).mkdir(parents=True)
        (inbox / unter / "alt.wav").write_bytes(b"x")
    with _db(tmp_path, []) as db:
        assert find_unregistered_inbox_files(db, inbox) == []


def test_fehlender_ordner_gibt_leere_liste(tmp_path: Path):
    with _db(tmp_path, []) as db:
        assert find_unregistered_inbox_files(db, tmp_path / "gibtsnicht") == []
