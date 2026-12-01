"""Gemeinsame Helfer der Bereichs-Router (`sc_digger.web.common.mount_router`, `tasks_path`)."""
from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest

from sc_digger.models import Config
from sc_digger.web import common, routes


class _RecordingRouter:
    """Minimaler Ersatz für `app.router`, der die angehängten Routen mitschreibt."""

    def __init__(self, *routes: str) -> None:
        self.routes = list(routes)
        self.marked = 0

    def _mark_routes_changed(self) -> None:
        self.marked += 1


class _App:
    def __init__(self, router) -> None:
        self.router = router


def test_mount_router_haengt_routen_hinten_an_und_meldet_die_aenderung():
    app_router = _RecordingRouter("bestehend")
    neuer_router = _RecordingRouter("neu-1", "neu-2")

    common.mount_router(_App(app_router), neuer_router)

    # Die bereits registrierten Routen behalten ihre Position, die neuen kommen hinten dran.
    assert app_router.routes == ["bestehend", "neu-1", "neu-2"]
    assert app_router.marked == 1


def test_mount_router_kommt_ohne_mark_routes_changed_aus():
    # Ältere Starlette-Versionen kennen die private Methode nicht; sie darf nicht Pflicht sein.
    app_router = type("Router", (), {"routes": []})()

    common.mount_router(_App(app_router), _RecordingRouter("a"))

    assert app_router.routes == ["a"]


def test_tasks_path_liegt_neben_der_state_db(tmp_path):
    cfg = Config({"state": {"db_path": str(tmp_path / "seen.sqlite")}})

    assert common.tasks_path(cfg) == tmp_path / "web-tasks.json"


def test_alle_bereichs_router_registrieren_ueber_den_gemeinsamen_helfer():
    """Kein Router-Modul schreibt den Anhang-Code erneut selbst aus.

    Die Zeilen (Routen anhängen, `_mark_routes_changed` prüfen) standen vorher in jedem
    Bereichs-Modul; laufen sie auseinander, verschiebt sich die Routen-Reihenfolge, die
    `tests/test_web_tracks_router.py` festhält.
    """
    module = [
        importlib.import_module(f"sc_digger.web.routes.{m.name}")
        for m in pkgutil.iter_modules(routes.__path__)
    ]
    assert module, "keine Router-Module gefunden"

    without_helper = []
    for mod in module:
        quelle = inspect.getsource(mod)
        if "def register(" not in quelle:
            continue
        if "mount_router(app, router)" not in quelle or "app.router.routes.extend" in quelle:
            without_helper.append(mod.__name__)

    assert without_helper == []


@pytest.mark.parametrize("name", ["intake", "reports", "digest", "tracks", "mix"])
def test_ausgelagerte_router_bringen_ihre_routen_mit(name):
    mod = importlib.import_module(f"sc_digger.web.routes.{name}")
    app_router = _RecordingRouter()

    mod.register(_App(app_router))

    assert app_router.routes == list(mod.router.routes)
    assert app_router.routes, f"{name}.register hängt keine Routen an"
