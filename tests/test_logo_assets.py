"""Tests für Logo-Assets, Web-Einbindung und Fallback-Cover."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from sc_digger.metadata import load_fallback_artwork
from sc_digger.models import Config
from sc_digger.web.app import create_app


def _minimal_cfg(tmp_path: Path) -> Config:
    return Config({
        "paths": {
            "collection_dir": str(tmp_path / "collection"),
            "inbox_dir": str(tmp_path / "inbox"),
        },
        "state": {
            "db_path": str(tmp_path / "state.db"),
            "track_db_path": str(tmp_path / "tracks.db"),
            "health_path": str(tmp_path / "health.json"),
        },
        "web": {},
    })


def test_logo_assets_exist_and_fallback_artwork_valid():
    res = load_fallback_artwork()
    assert res is not None
    data, mime = res
    assert mime == "image/jpeg"
    assert data.startswith(b"\xff\xd8\xff")
    assert len(data) > 1000

    root = Path(__file__).resolve().parent.parent
    for rel in (
        "sc_digger/web/static/img/logo-light.png",
        "sc_digger/web/static/img/logo-dark.png",
        "sc_digger/web/static/img/favicon-32.png",
        "sc_digger/web/static/img/favicon-192.png",
        "sc_digger/web/static/img/apple-touch-icon.png",
        "sc_digger/web/static/img/cover-fallback.jpg",
        "sc_digger/web/static/manifest.json",
        "docs/assets/telegram-avatar.png",
        "docs/assets/social-preview.png",
    ):
        assert (root / rel).is_file(), f"Asset fehlt: {rel}"


def test_web_serves_logo_favicon_and_manifest(tmp_path: Path):
    app = create_app(_minimal_cfg(tmp_path), password="", allow_anonymous=True)
    client = TestClient(app)

    r_logo = client.get("/static/img/logo-light.png")
    assert r_logo.status_code == 200
    assert r_logo.content.startswith(b"\x89PNG\r\n\x1a\n")

    r_fav = client.get("/favicon.ico")
    assert r_fav.status_code == 200
    assert r_fav.content.startswith(b"\x89PNG\r\n\x1a\n")

    r_manifest = client.get("/static/manifest.json")
    assert r_manifest.status_code == 200
    assert r_manifest.json()["short_name"] == "sc-digger"

    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "/static/img/logo-light.png" in r_home.text
    assert "/static/img/favicon-32.png" in r_home.text
    assert "/static/manifest.json" in r_home.text
