from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_roadmap_widersprueche_und_veraltete_stellen_bereinigt():
    roadmap = _read("ROADMAP.md")
    assert "nur lesen + Tags ergänzen" not in roadmap
    assert "eine eigene Seite `/intake` gibt es nicht" not in roadmap
    assert "MP3-Global-Gain folgt als eigenes Issue" not in roadmap
    assert "### 3.11 Rekordbox-Komfort (🔵 Geplant)" not in roadmap
    assert "Verkettung fehlt" not in roadmap


def test_readme_nennt_aktuelle_befehle_und_web_routen():
    readme = _read("README.md")
    for begriff in ("energy-backfill", "/kaufliste", "/sync_xml", "/mixesdb", "/verlauf"):
        assert begriff in readme, f"{begriff} fehlt in README.md"
    assert "CHANGELOG.md" in readme


def test_entwicklung_modultabelle_vollstaendig():
    entwicklung = _read("ENTWICKLUNG.md")
    erwartete_module = (
        "curator.py",
        "db_migrations.py",
        "db_models.py",
        "mixesdb.py",
        "profiles.py",
        "smartlists.py",
        "tags.py",
        "web/tasks.py",
        "web/db_jobs.py",
        "web/db_digest.py",
        "web/routes/mix.py",
        "web/routes/jobs.py",
        "web/routes/digest.py",
        "web/routes/mixesdb.py",
    )
    for mod in erwartete_module:
        assert mod in entwicklung, f"{mod} fehlt in ENTWICKLUNG.md"


def test_funktionen_doku_kein_veralteter_embedding_hinweis():
    doku = _read("docs/funktionen.md")
    assert "bekommt aber noch keine Daten" not in doku
