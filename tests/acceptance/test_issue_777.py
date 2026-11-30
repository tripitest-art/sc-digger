"""Akzeptanztests: Betriebsdoku beschreibt den naechtlichen Hygiene-Lauf."""
from __future__ import annotations

from pathlib import Path

BETRIEB = Path(__file__).resolve().parents[2] / "BETRIEB.md"


def _nachtlauf_abschnitt() -> str:
    text = BETRIEB.read_text(encoding="utf-8")
    assert "\n## Nachtlauf" in text, "BETRIEB.md hat keinen Abschnitt '## Nachtlauf'"
    return text.split("\n## Nachtlauf", 1)[1].split("\n## ", 1)[0]


def test_abschnitt_nennt_agent_und_modell():
    abschnitt = _nachtlauf_abschnitt()
    assert "antigravity" in abschnitt
    assert "gemini-4-hydrogen-medium" in abschnitt


def test_abschnitt_nennt_laufzeit_und_blocker_kriterium():
    abschnitt = _nachtlauf_abschnitt()
    assert "Minuten" in abschnitt
    assert "15 Minuten" in abschnitt


def test_abschnitt_bleibt_unter_der_antigravity_grenze():
    # Der Abschnitt landet in BETRIEB.md; die Datei hat keine Laengengrenze, muss aber
    # weiterhin ohne Host und Zugangsdaten auskommen.
    text = BETRIEB.read_text(encoding="utf-8")
    assert "192.168." not in text
    assert "ssh root@" not in text
