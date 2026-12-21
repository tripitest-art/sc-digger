"""Tests für den Next-Track-Recommender (Issue #841).

Prüft:
- Alle 4 DJ-Modi (keep_vibe, push_harder, take_breath, surprise)
- Fehlende Felder (bpm, key_camelot, energy, taste_score, vector = None)
- Ausschluss von Seed & exclude_ids, limit <= 0, Tie-Break nach track_id, ungültiger Modus
- format_next_tracks (mit Treffern und leer)
- query_next_tracks (rein lesend, fehlende DB/Track, rejected-Ausschluss, Modell-Trennung)
- Web-API GET /api/tracks/{track_id}/next (401, 200, 400, 404, mode/limit/exclude)
- Web-UI /tracks (Aktionsspalte, Sticky DJ Deck Bar, Panel & 4 Modi)
- CLI-Dispatch (next <id> --mode ... --limit ... --exclude ...)
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from sc_digger import main as main_mod
from sc_digger.db import TrackDB, TrackRecord
from sc_digger.embeddings import pack_vector
from sc_digger.models import Config
from sc_digger.recommender import (
    NextTrackCandidate,
    RecommendMode,
    format_next_tracks,
    recommend_next_tracks,
)
from sc_digger.web.app import create_app
from sc_digger.web.database import query_next_tracks

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "test-recommender-pw"
AUTH = ("sc-digger", PASSWORD)


def _cand(
    tid: int,
    *,
    artist: str | None = "Artist A",
    title: str | None = "Track",
    bpm: float | None = 155.0,
    key: str | None = "8A",
    energy: int | None = 3,
    breakdown_ratio: float | None = 0.12,
    centroid: float | None = 2500.0,
    taste: float | None = 0.8,
    vec: list[float] | None = None,
    status: str | None = "archive",
) -> NextTrackCandidate:
    return NextTrackCandidate(
        track_id=tid,
        artist=artist,
        title=title,
        bpm=bpm,
        key_camelot=key,
        energy=energy,
        breakdown_ratio=breakdown_ratio,
        spectral_centroid_hz=centroid,
        taste_score=taste,
        vector=vec,
        status=status,
    )


def _make_cfg(tmp_path: Path) -> tuple[Config, Path]:
    track_db = tmp_path / "tracks.sqlite"
    state_db = tmp_path / "seen.sqlite"
    cfg = Config.load(ROOT / "config.yaml")
    cfg.raw["state"] = {
        "db_path": str(state_db),
        "track_db_path": str(track_db),
        "health_db_path": str(state_db),
    }
    return cfg, track_db


def test_keep_vibe_gewichtung_und_tie_breaking():
    seed = _cand(1, artist="Seed", bpm=155.0, key="8A", energy=3, vec=[1.0, 0.0, 0.0])
    # Identische Werte -> stabil nach track_id aufsteigend sortiert
    c_high_id = _cand(20, artist="Other", bpm=155.0, key="8A", energy=3, taste=0.8, vec=[1.0, 0.0, 0.0])
    c_low_id = _cand(10, artist="Other", bpm=155.0, key="8A", energy=3, taste=0.8, vec=[1.0, 0.0, 0.0])
    c_rel = _cand(30, artist="Other", bpm=155.0, key="8B", energy=3, taste=0.8, vec=[1.0, 0.0, 0.0])

    res = recommend_next_tracks(seed, [c_high_id, c_rel, c_low_id], mode="keep_vibe", limit=10)
    assert [r.candidate.track_id for r in res] == [10, 20, 30]
    assert res[0].match_score == pytest.approx(res[1].match_score)
    assert res[0].harmonic_score == 1.0
    assert res[2].harmonic_score is not None and res[2].harmonic_score < 1.0


def test_push_harder_und_take_breath_feine_abstufung():
    seed = _cand(1, bpm=155.0, key="8A", energy=3, vec=[1.0, 0.0, 0.0])
    plus_two = _cand(2, bpm=157.0, key="8A", energy=4, taste=0.8, vec=[0.95, 0.1, 0.0])
    flat = _cand(3, bpm=155.0, key="8A", energy=3, taste=0.8, vec=[0.95, 0.1, 0.0])
    minus_two = _cand(4, bpm=153.0, key="8A", energy=2, taste=0.8, vec=[0.95, 0.1, 0.0])

    res_push = recommend_next_tracks(seed, [minus_two, flat, plus_two], mode=RecommendMode.PUSH_HARDER)
    assert [r.candidate.track_id for r in res_push] == [2, 3, 4]

    res_breath = recommend_next_tracks(seed, [plus_two, flat, minus_two], mode=RecommendMode.TAKE_BREATH)
    assert [r.candidate.track_id for r in res_breath] == [4, 3, 2]


def test_surprise_bevorzugt_mittlere_aehnlichkeit_und_anderen_artist():
    seed = _cand(1, artist="Same Artist", bpm=155.0, key="8A", energy=3, vec=[1.0, 0.0, 0.0])
    # Sehr ähnliches Embedding + gleicher Artist -> im Surprise-Modus abgestraft
    clone = _cand(2, artist="Same Artist", bpm=155.0, key="8A", energy=3, taste=0.9, vec=[1.0, 0.0, 0.0])
    # Moderates Embedding (cos=0.2 -> embedding_score=0.6) + anderer Artist + kompatibles BPM/Key + guter Taste
    fresh = _cand(3, artist="Fresh Artist", bpm=156.0, key="9A", energy=3, taste=0.9, vec=[0.2, 0.9798, 0.0])
    # Komplett unpassend (fern, hohes Delta-BPM, schlechter Taste)
    clash = _cand(4, artist="Clash", bpm=138.0, key="2B", energy=5, taste=0.1, vec=[-1.0, 0.0, 0.0])

    res = recommend_next_tracks(seed, [clone, clash, fresh], mode=RecommendMode.SURPRISE)
    assert [r.candidate.track_id for r in res] == [3, 2, 4]
    assert res[0].embedding_score == pytest.approx(0.6, abs=0.01)


def test_fehlende_felder_und_renormierung_und_limit_null():
    seed = _cand(1, bpm=None, key=None, energy=None, taste=None, vec=None)
    # Nur BPM/Key fehlen, taste vorhanden -> taste trägt Score 1.0 nach Renormierung
    c_taste = _cand(2, bpm=None, key=None, energy=None, taste=0.75, vec=None)
    # Gar keine Merkmale vorhanden -> match_score == 0.0
    c_empty = _cand(3, artist=None, bpm=None, key=None, energy=None, taste=None, vec=None)

    res = recommend_next_tracks(seed, [c_empty, c_taste], mode="keep_vibe")
    assert [r.candidate.track_id for r in res] == [2, 3]
    assert res[0].match_score == pytest.approx(0.75)
    assert res[0].bpm_score is None
    assert res[0].energy_score is None
    assert res[0].harmonic_score is None
    assert res[0].embedding_score is None
    assert res[0].used_embedding is False
    assert res[1].match_score == 0.0

    # Unterschiedliche Vektorlängen fallen sauber auf used_embedding=False zurück
    seed_vec = _cand(10, vec=[1.0, 0.0])
    cand_bad_vec = _cand(11, vec=[1.0, 0.0, 0.0])
    res_mismatch = recommend_next_tracks(seed_vec, [cand_bad_vec], mode="keep_vibe")
    assert res_mismatch[0].used_embedding is False
    assert res_mismatch[0].embedding_score is None

    assert recommend_next_tracks(seed, [c_taste], limit=0) == []
    assert recommend_next_tracks(seed, [c_taste], limit=-3) == []


def test_format_next_tracks_ausgabe():
    seed = _cand(1, artist="Svetec", title="Acid Kick", bpm=155.0, key="8A", energy=4)
    c2 = _cand(2, artist="Viper XXL", title="Schranz Tool", bpm=156.0, key="9A", energy=4, taste=0.85, vec=[1.0, 0.0])
    results = recommend_next_tracks(_cand(1, vec=[1.0, 0.0]), [c2], mode="keep_vibe")

    text = format_next_tracks(seed, results, mode="keep_vibe")
    assert "Keep Vibe" in text
    assert "Svetec – Acid Kick" in text
    assert "Viper XXL – Schranz Tool" in text
    assert "Taste 85%" in text

    empty_text = format_next_tracks(seed, [], mode="surprise")
    assert "Surprise" in empty_text
    assert "Keine passenden Anschlusstracks gefunden." in empty_text


def test_query_next_tracks_read_only_und_rejected_ausschluss(tmp_path: Path):
    missing = tmp_path / "missing.sqlite"
    assert query_next_tracks(missing, 1) is None
    assert not missing.exists()

    _, db_path = _make_cfg(tmp_path)
    with TrackDB(db_path) as db:
        t1 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "1.flac"), mtime=0.0, size=10,
            artist="Seed", title="One", status="archive", bpm=155.0, key_camelot="8A", energy=3,
        ))
        t2 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "2.flac"), mtime=0.0, size=10,
            artist="Valid", title="Two", status="inbox", bpm=155.0, key_camelot="8A", energy=3,
        ))
        t3 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "3.flac"), mtime=0.0, size=10,
            artist="Fake", title="Rejected", status="rejected", bpm=155.0, key_camelot="8A", energy=3,
        ))
        t4 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "4.flac"), mtime=0.0, size=10,
            artist="OtherModel", title="Four", status="archive", bpm=158.0, key_camelot="8A", energy=3,
        ))
        assert t1.id and t2.id and t3.id and t4.id
        db.db.execute(
            "INSERT INTO track_embeddings (track_id, model, dim, vector) VALUES (?, ?, ?, ?)",
            (t1.id, "maest", 3, pack_vector([1.0, 0.0, 0.0])),
        )
        db.db.execute(
            "INSERT INTO track_embeddings (track_id, model, dim, vector) VALUES (?, ?, ?, ?)",
            (t2.id, "maest", 3, pack_vector([0.9, 0.1, 0.0])),
        )
        # Anderes Modell + andere Dimension darf nicht crashen, sondern nutzt Fallback
        db.db.execute(
            "INSERT INTO track_embeddings (track_id, model, dim, vector) VALUES (?, ?, ?, ?)",
            (t4.id, "mfcc", 2, pack_vector([0.5, 0.5])),
        )
        db.db.commit()

    payload = query_next_tracks(db_path, t1.id, mode="keep_vibe", limit=10)
    assert payload is not None
    assert payload["used_embedding"] is True
    ids = [item["track_id"] for item in payload["results"]]
    assert t3.id not in ids
    assert ids == [t2.id, t4.id]
    assert payload["results"][0]["used_embedding"] is True
    assert payload["results"][1]["used_embedding"] is False


def test_api_tracks_next_statuscodes_und_parameter(tmp_path: Path):
    cfg, db_path = _make_cfg(tmp_path)
    with TrackDB(db_path) as db:
        t1 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "1.flac"), mtime=0.0, size=10,
            artist="Seed", title="One", status="archive", bpm=155.0, key_camelot="8A", energy=3,
        ))
        t2 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "2.flac"), mtime=0.0, size=10,
            artist="Harder", title="Two", status="archive", bpm=157.0, key_camelot="8A", energy=5,
        ))
        t3 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "3.flac"), mtime=0.0, size=10,
            artist="Softer", title="Three", status="archive", bpm=153.0, key_camelot="8A", energy=1,
        ))

    client = TestClient(create_app(cfg, password=PASSWORD))

    assert client.get(f"/api/tracks/{t1.id}/next").status_code == 401

    r_400_mode = client.get(f"/api/tracks/{t1.id}/next?mode=ungueltig", auth=AUTH)
    assert r_400_mode.status_code == 400

    r_400_excl = client.get(f"/api/tracks/{t1.id}/next?exclude=abc", auth=AUTH)
    assert r_400_excl.status_code == 400

    r_404 = client.get("/api/tracks/99999/next?mode=keep_vibe", auth=AUTH)
    assert r_404.status_code == 404

    r_push = client.get(f"/api/tracks/{t1.id}/next?mode=push_harder&limit=1", auth=AUTH)
    assert r_push.status_code == 200
    data_push = r_push.json()
    assert data_push["mode"] == "push_harder"
    assert len(data_push["results"]) == 1
    assert data_push["results"][0]["track_id"] == t2.id

    r_excl = client.get(f"/api/tracks/{t1.id}/next?mode=push_harder&exclude={t2.id}", auth=AUTH)
    assert r_excl.status_code == 200
    assert [r["track_id"] for r in r_excl.json()["results"]] == [t3.id]

    r_ui = client.get("/tracks", auth=AUTH)
    assert r_ui.status_code == 200
    assert 'id="next-panel"' in r_ui.text
    assert "data-next-btn" in r_ui.text
    assert "data-deck-next-btn" in r_ui.text
    assert "showNextTracks" in r_ui.text
    assert "playTrackDirect" in r_ui.text
    for mode_key in ("keep_vibe", "push_harder", "take_breath", "surprise"):
        assert mode_key in r_ui.text


def test_cli_dispatch_next_und_fehler_bei_unbekannter_id(tmp_path: Path, monkeypatch, capsys):
    cfg, db_path = _make_cfg(tmp_path)
    cfg_path = tmp_path / "test_config.yaml"
    import yaml

    cfg_path.write_text(yaml.safe_dump(cfg.raw), encoding="utf-8")

    with TrackDB(db_path) as db:
        t1 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "1.flac"), mtime=0.0, size=10,
            artist="Seed", title="One", status="archive", bpm=155.0, key_camelot="8A", energy=3,
        ))
        t2 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "2.flac"), mtime=0.0, size=10,
            artist="Excluded", title="SkipMe", status="archive", bpm=157.0, key_camelot="8A", energy=5,
        ))
        t3 = db.upsert_track(TrackRecord(
            path=str(tmp_path / "3.flac"), mtime=0.0, size=10,
            artist="Kept", title="PickMe", status="archive", bpm=154.0, key_camelot="8A", energy=2,
        ))

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sc_digger.main",
            "next",
            str(t1.id),
            "--config",
            str(cfg_path),
            "--mode",
            "take_breath",
            "--limit",
            "5",
            "--exclude",
            str(t2.id),
        ],
    )
    main_mod.cli()
    out = capsys.readouterr().out
    assert "Take Breath" in out
    assert "PickMe" in out
    assert "SkipMe" not in out

    with pytest.raises(ValueError):
        main_mod.run_next_cmd(cfg, track_id=99999)
