"""Akzeptanztests für Issue #805: Das Seiten-CSS der Unterseiten kommt beim Browser an.

`audit`, `config_preview`, `config_verlauf`, `durchhoeren`, `smartlists` und `statistik` füllen
einen Block `extra_head`, den `base.html` nicht kennt — ihr `<style>`-Block wird deshalb nie
gerendert. Geprüft wird über HTTP, dass die Regeln der Seiten im gelieferten HTML stehen, im
`<head>` und nach dem Basis-Stil, und dass Seiten ohne eigenen Block unverändert bleiben.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sc_digger.models import Config
from sc_digger.web.app import create_app

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "sc_digger" / "web" / "templates"
PASSWORD = "seiten-css-password"
AUTH = ("sc-digger", PASSWORD)

# Seite → erste Regel ihres eigenen Stilblocks. `{` gehört dazu: das Markup nutzt dieselben
# Klassennamen, nur eine CSS-Regel beweist, dass der Stilblock ausgeliefert wird.
SEITEN = {
    "/audit": ".audit-head",
    "/smartlists": ".smartlists-head",
    "/digest/durchhoeren": ".dh-head",
    "/config/verlauf": ".verlauf-head",
    "/statistik?days=7": ".stat-head",
}


def _cfg(tmp_path: Path) -> Config:
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(tmp_path / "seen.sqlite"),
        "track_db_path": str(tmp_path / "tracks.sqlite"),
    }
    cfg.raw["download"] = {
        "inbox_dir": str(tmp_path / "inbox"),
        "collection_dir": str(tmp_path / "collection"),
    }
    return cfg


def _client(tmp_path: Path) -> TestClient:
    # base_path/local_path nötig: ohne sie registriert create_app die /config-Seiten nicht.
    return TestClient(create_app(
        _cfg(tmp_path), password=PASSWORD,
        base_path=ROOT / "config.yaml", local_path=tmp_path / "config.local.yaml"))


def _seite(tmp_path: Path, pfad: str) -> str:
    antwort = _client(tmp_path).get(pfad, auth=AUTH)
    assert antwort.status_code == 200, f"{pfad} lieferte {antwort.status_code}"
    return antwort.text


def _regel(html: str, klasse: str) -> int:
    """Position der CSS-Regel `klasse {` im HTML, -1 wenn sie fehlt."""
    treffer = re.search(re.escape(klasse) + r"\s*\{", html)
    return treffer.start() if treffer else -1


@pytest.mark.parametrize("pfad,klasse", sorted(SEITEN.items()))
def test_seitenstil_kommt_beim_browser_an(tmp_path: Path, pfad: str, klasse: str):
    html = _seite(tmp_path, pfad)

    assert _regel(html, klasse) >= 0, f"Stilregel {klasse} fehlt im HTML von {pfad}"


@pytest.mark.parametrize("pfad,klasse", sorted(SEITEN.items()))
def test_seitenstil_steht_im_head_nach_dem_basisblock(tmp_path: Path, pfad: str, klasse: str):
    html = _seite(tmp_path, pfad)
    position = _regel(html, klasse)
    basis_ende = html.index("</style>")          # der erste Stilblock ist der Basisstil

    assert position > basis_ende, f"Stilregel {klasse} steht vor dem Basisstil und überschreibt ihn nicht"
    assert position < html.index("</head>"), f"Stilregel {klasse} steht nicht im <head>"


def test_basislayout_definiert_den_block_genau_einmal_im_head():
    basis = (TEMPLATES / "base.html").read_text(encoding="utf-8")

    assert basis.count("{% block extra_head %}") == 1
    assert basis.count("{% endblock %}") >= 1
    assert basis.index("</style>") < basis.index("{% block extra_head %}") < basis.index("</head>")


def test_alle_sechs_vorlagen_fuellen_den_block():
    vorlagen = ["audit", "config_preview", "config_verlauf", "durchhoeren", "smartlists", "statistik"]

    for name in vorlagen:
        text = (TEMPLATES / f"{name}.html").read_text(encoding="utf-8")
        assert "{% block extra_head %}" in text, f"{name}.html füllt den Block nicht"
        assert "<style>" in text, f"{name}.html hat keinen eigenen Stilblock"
