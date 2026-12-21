from pathlib import Path

import pytest

from sc_digger.db import TrackDB, TrackRecord
from sc_digger.embeddings import pack_vector
from sc_digger.main import run_next_cmd
from sc_digger.recommender import (
    NextTrackCandidate,
    RecommendMode,
    format_next_tracks,
    recommend_next_tracks,
)
from sc_digger.web.database import query_next_tracks


def _cand(
    tid: int,
    *,
    artist: str = "A",
    title: str = "T",
    bpm: float = 155.0,
    key: str = "8A",
    energy: int = 3,
    taste: float | None = 0.8,
    vec: list[float] | None = None,
) -> NextTrackCandidate:
    return NextTrackCandidate(
        track_id=tid,
        artist=artist,
        title=title,
        bpm=bpm,
        key_camelot=key,
        energy=energy,
        breakdown_ratio=0.1,
        spectral_centroid_hz=2500.0,
        taste_score=taste,
        vector=vec,
        status="archive",
    )


def test_keep_vibe_bevorzugt_klanglich_und_harmonisch_passenden_track():
    seed = _cand(1, artist="Seed", bpm=155.0, key="8A", energy=3, vec=[1.0, 0.0, 0.0])
    near = _cand(2, artist="Near", bpm=156.0, key="8A", energy=3, taste=0.9, vec=[0.98, 0.1, 0.0])
    far = _cand(3, artist="Far", bpm=142.0, key="2B", energy=5, taste=0.2, vec=[-1.0, 0.0, 0.0])

    res = recommend_next_tracks(seed, [seed, far, near], mode=RecommendMode.KEEP_VIBE, limit=5)
    assert [r.candidate.track_id for r in res] == [2, 3]
    assert res[0].match_score > res[1].match_score
    assert res[0].used_embedding is True


def test_push_harder_und_take_breath_steuern_energie_und_bpm():
    seed = _cand(1, bpm=155.0, key="8A", energy=3, vec=[1.0, 0.0, 0.0])
    harder = _cand(2, bpm=157.0, key="8A", energy=5, vec=[0.9, 0.2, 0.0])
    softer = _cand(3, bpm=153.0, key="8A", energy=1, vec=[0.9, 0.2, 0.0])

    res_push = recommend_next_tracks(seed, [harder, softer], mode="push_harder")
    assert res_push[0].candidate.track_id == 2

    res_breath = recommend_next_tracks(seed, [harder, softer], mode="take_breath")
    assert res_breath[0].candidate.track_id == 3


def test_exclude_und_fallback_ohne_embedding_und_ungueltiger_modus():
    seed = _cand(1, bpm=155.0, key="8A", energy=3, vec=None)
    c2 = _cand(2, bpm=155.0, key="8A", energy=3, vec=None)
    c3 = _cand(3, bpm=156.0, key="9A", energy=3, vec=None)

    res = recommend_next_tracks(seed, [c2, c3], mode="keep_vibe", exclude_ids=[2])
    assert [r.candidate.track_id for r in res] == [3]
    assert res[0].used_embedding is False
    assert 0.0 <= res[0].match_score <= 1.0

    with pytest.raises(ValueError):
        recommend_next_tracks(seed, [c2], mode="ungueltig")


def test_query_next_tracks_und_cli_run_next_cmd(tmp_path: Path):
    db_path = tmp_path / "tracks.db"
    db = TrackDB(db_path)
    r1 = db.upsert_track(TrackRecord(path=str(tmp_path / "1.flac"), mtime=0.0, size=100, artist="Seed", title="One", status="archive", bpm=155.0, key_camelot="8A", energy=3))
    r2 = db.upsert_track(TrackRecord(path=str(tmp_path / "2.flac"), mtime=0.0, size=100, artist="Next", title="Two", status="archive", bpm=156.0, key_camelot="8A", energy=4))
    assert r1.id is not None and r2.id is not None
    t1, t2 = r1.id, r2.id
    db.db.execute("INSERT INTO track_embeddings (track_id, model, dim, vector) VALUES (?, ?, ?, ?)", (t1, "m1", 3, pack_vector([1.0, 0.0, 0.0])))
    db.db.execute("INSERT INTO track_embeddings (track_id, model, dim, vector) VALUES (?, ?, ?, ?)", (t2, "m1", 3, pack_vector([0.95, 0.1, 0.0])))
    db.db.commit()
    db.close()

    assert query_next_tracks(tmp_path / "missing.db", t1) is None
    assert query_next_tracks(db_path, 99999) is None

    payload = query_next_tracks(db_path, t1, mode="push_harder", limit=5)
    assert payload is not None
    assert payload["mode"] == "push_harder"
    assert len(payload["results"]) == 1
    assert payload["results"][0]["track_id"] == t2

    cfg = {"state": {"track_db_path": str(db_path)}}
    out = run_next_cmd(cfg, track_id=t1, mode="push_harder", limit=5)
    assert "Two" in out
    assert isinstance(format_next_tracks(_cand(t1), []), str)
