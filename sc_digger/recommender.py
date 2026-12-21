"""Next-Track-Recommender: musikalisch passende Anschlusstracks in 4 DJ-Modi.

Bewertet Kandidaten relativ zu einem Ausgangstrack über Audio-Embeddings
(Kosinus-Ähnlichkeit), BPM-Verlauf, Energie-Stufe, Camelot-Harmonik und Taste-Score.
Fehlende Merkmale werden übersprungen und die Gewichte der vorhandenen Komponenten
auf Summe 1.0 renormiert, sodass auch Tracks ohne Embedding oder Taste-Score
ein belastbares Ranking erhalten.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Sequence

from .dj_export import TRANSITION_COST, camelot_relation
from .embeddings import cosine_similarity

_MAX_HARMONIC_COST = TRANSITION_COST["fern"]

_MODE_LABELS: dict[str, str] = {
    "keep_vibe": "Keep Vibe",
    "push_harder": "Push Harder",
    "take_breath": "Take Breath",
    "surprise": "Surprise",
}

# Schranz-Gewichtung: Audio-Embedding und Energie wiegen stärker als reine Camelot-Harmonik.
_MODE_WEIGHTS: dict[str, dict[str, float]] = {
    "keep_vibe": {
        "embedding": 0.40,
        "bpm": 0.20,
        "energy": 0.15,
        "harmonic": 0.15,
        "taste": 0.10,
    },
    "push_harder": {
        "embedding": 0.30,
        "bpm": 0.20,
        "energy": 0.30,
        "harmonic": 0.10,
        "taste": 0.10,
    },
    "take_breath": {
        "embedding": 0.30,
        "bpm": 0.20,
        "energy": 0.30,
        "harmonic": 0.10,
        "taste": 0.10,
    },
    "surprise": {
        "embedding": 0.20,
        "bpm": 0.20,
        "energy": 0.05,
        "harmonic": 0.20,
        "taste": 0.20,
        "artist_diversity": 0.15,
    },
}


class RecommendMode(str, Enum):
    KEEP_VIBE = "keep_vibe"
    PUSH_HARDER = "push_harder"
    TAKE_BREATH = "take_breath"
    SURPRISE = "surprise"


@dataclass(frozen=True)
class NextTrackCandidate:
    """Ein Track als Ausgangspunkt oder Kandidat für den Next-Track-Recommender."""

    track_id: int
    artist: str | None
    title: str | None
    bpm: float | None
    key_camelot: str | None
    energy: int | None                       # 1..5
    breakdown_ratio: float | None            # 0..1
    spectral_centroid_hz: float | None
    taste_score: float | None                # 0..1
    vector: Sequence[float] | None = None    # Audio-Embedding (optional)
    status: str | None = None


@dataclass(frozen=True)
class NextTrackResult:
    """Ein bewerteter Anschluss-Vorschlag mit Gesamt-Match (0..1) und Teil-Scores."""

    candidate: NextTrackCandidate
    match_score: float                       # 0.0 .. 1.0
    embedding_score: float | None            # 0.0 .. 1.0 (normiert aus Cosine) oder None
    bpm_score: float | None                  # 0.0 .. 1.0 oder None
    energy_score: float | None               # 0.0 .. 1.0 oder None
    harmonic_score: float | None             # 0.0 .. 1.0 (über dj_export.camelot_relation) oder None
    taste_score: float | None                # 0.0 .. 1.0 oder None
    used_embedding: bool


def _resolve_mode(mode: RecommendMode | str) -> RecommendMode:
    if isinstance(mode, RecommendMode):
        return mode
    if isinstance(mode, str):
        try:
            return RecommendMode(mode.strip().lower())
        except ValueError as exc:
            raise ValueError(f"Unbekannter Recommender-Modus: {mode!r}") from exc
    raise ValueError(f"Unbekannter Recommender-Modus: {mode!r}")


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _score_embedding(
    seed_vec: Sequence[float] | None,
    cand_vec: Sequence[float] | None,
) -> float | None:
    if seed_vec is None or cand_vec is None:
        return None
    if len(seed_vec) == 0 or len(cand_vec) == 0 or len(seed_vec) != len(cand_vec):
        return None
    try:
        cos = cosine_similarity(seed_vec, cand_vec)
    except ValueError:
        return None
    return _clamp01((cos + 1.0) / 2.0)


def _score_bpm(
    seed_bpm: float | None,
    cand_bpm: float | None,
    mode: RecommendMode,
) -> float | None:
    if seed_bpm is None or cand_bpm is None:
        return None
    if not (math.isfinite(seed_bpm) and math.isfinite(cand_bpm)):
        return None
    if seed_bpm <= 0.0 or cand_bpm <= 0.0:
        return None

    dbpm = float(cand_bpm) - float(seed_bpm)
    if mode is RecommendMode.PUSH_HARDER:
        if 0.0 <= dbpm <= 3.0:
            # Leicht steigendes Tempo (0..+3 BPM) wird leicht bevorzugt.
            return 0.90 + 0.10 * min(dbpm, 2.0) / 2.0
        if dbpm > 3.0:
            return _clamp01(1.0 - (dbpm - 3.0) / 7.0)
        return _clamp01(0.85 - abs(dbpm) / 6.0)

    if mode is RecommendMode.TAKE_BREATH:
        if -3.0 <= dbpm <= 0.0:
            return 0.90 + 0.10 * min(abs(dbpm), 2.0) / 2.0
        if dbpm < -3.0:
            return _clamp01(1.0 - (-3.0 - dbpm) / 7.0)
        return _clamp01(0.85 - dbpm / 6.0)

    return _clamp01(1.0 - abs(dbpm) / 10.0)


def _score_energy(
    seed_energy: int | None,
    cand_energy: int | None,
    mode: RecommendMode,
) -> float | None:
    if seed_energy is None or cand_energy is None:
        return None
    denergy = int(cand_energy) - int(seed_energy)

    if mode is RecommendMode.PUSH_HARDER:
        if denergy in (1, 2):
            return 1.0
        if denergy >= 3:
            return 0.85
        if denergy == 0:
            return 0.50
        if denergy == -1:
            return 0.20
        return 0.0

    if mode is RecommendMode.TAKE_BREATH:
        if denergy in (-1, -2):
            return 1.0
        if denergy <= -3:
            return 0.85
        if denergy == 0:
            return 0.50
        if denergy == 1:
            return 0.20
        return 0.0

    return _clamp01(1.0 - abs(denergy) / 4.0)


def _score_harmonic(seed_key: str | None, cand_key: str | None) -> float | None:
    rel = camelot_relation(seed_key, cand_key)
    if rel == "unbekannt":
        return None
    cost = TRANSITION_COST.get(rel, _MAX_HARMONIC_COST)
    return _clamp01(1.0 - cost / _MAX_HARMONIC_COST)


def _score_taste(taste_score: float | None) -> float | None:
    if taste_score is None or isinstance(taste_score, bool) or not math.isfinite(taste_score):
        return None
    return _clamp01(float(taste_score))


def _score_artist_diversity(seed_artist: str | None, cand_artist: str | None) -> float | None:
    s = (seed_artist or "").strip().lower()
    c = (cand_artist or "").strip().lower()
    if not s or not c:
        return None
    return 0.0 if s == c else 1.0


def _score_candidate(
    seed: NextTrackCandidate,
    cand: NextTrackCandidate,
    mode: RecommendMode,
) -> NextTrackResult:
    emb_score = _score_embedding(seed.vector, cand.vector)
    bpm_score = _score_bpm(seed.bpm, cand.bpm, mode)
    energy_score = _score_energy(seed.energy, cand.energy, mode)
    harmonic_score = _score_harmonic(seed.key_camelot, cand.key_camelot)
    taste_score = _score_taste(cand.taste_score)

    # In `surprise` zählt bewusst mittlere (statt maximaler) Embedding-Ähnlichkeit,
    # während NextTrackResult.embedding_score weiterhin die normierte Kosinus-Ähnlichkeit trägt.
    emb_for_mode = emb_score
    if emb_score is not None and mode is RecommendMode.SURPRISE:
        emb_for_mode = _clamp01(1.0 - abs(emb_score - 0.6) / 0.6)

    components: dict[str, float | None] = {
        "embedding": emb_for_mode,
        "bpm": bpm_score,
        "energy": energy_score,
        "harmonic": harmonic_score,
        "taste": taste_score,
    }
    if mode is RecommendMode.SURPRISE:
        components["artist_diversity"] = _score_artist_diversity(seed.artist, cand.artist)

    weights = _MODE_WEIGHTS[mode.value]
    weighted_sum = 0.0
    total_weight = 0.0
    for name, weight in weights.items():
        val = components.get(name)
        if val is not None:
            weighted_sum += weight * val
            total_weight += weight

    match_score = _clamp01(weighted_sum / total_weight) if total_weight > 0.0 else 0.0

    return NextTrackResult(
        candidate=cand,
        match_score=match_score,
        embedding_score=emb_score,
        bpm_score=bpm_score,
        energy_score=energy_score,
        harmonic_score=harmonic_score,
        taste_score=taste_score,
        used_embedding=emb_score is not None,
    )


def recommend_next_tracks(
    seed: NextTrackCandidate,
    candidates: Iterable[NextTrackCandidate],
    *,
    mode: RecommendMode | str = RecommendMode.KEEP_VIBE,
    limit: int = 10,
    exclude_ids: Iterable[int] = (),
) -> list[NextTrackResult]:
    """Berechnet die besten `limit` Anschlusstracks für `seed` im gewählten `mode`."""
    resolved_mode = _resolve_mode(mode)
    if limit <= 0:
        return []

    excluded = {seed.track_id, *exclude_ids}
    scored: list[NextTrackResult] = []
    for cand in candidates:
        if cand.track_id in excluded:
            continue
        scored.append(_score_candidate(seed, cand, resolved_mode))

    scored.sort(key=lambda res: (-res.match_score, res.candidate.track_id))
    return scored[:limit]


def _fmt_track_label(cand: NextTrackCandidate) -> str:
    artist = (cand.artist or "").strip()
    title = (cand.title or "").strip()
    if artist and title:
        return f"{artist} – {title}"
    return artist or title or f"Track #{cand.track_id}"


def format_next_tracks(
    seed: NextTrackCandidate,
    results: Sequence[NextTrackResult],
    *,
    mode: RecommendMode | str = RecommendMode.KEEP_VIBE,
) -> str:
    """Menschenlesbare deutschsprachige Ausgabe für CLI."""
    resolved_mode = _resolve_mode(mode)
    mode_label = _MODE_LABELS[resolved_mode.value]
    seed_parts: list[str] = []
    if seed.bpm is not None:
        seed_parts.append(f"{seed.bpm:g} BPM")
    if seed.key_camelot:
        seed_parts.append(seed.key_camelot)
    if seed.energy is not None:
        seed_parts.append(f"E{seed.energy}")
    seed_meta = f" ({', '.join(seed_parts)})" if seed_parts else ""

    lines = [
        f"Next-Track-Vorschläge [{mode_label}] für #{seed.track_id}: {_fmt_track_label(seed)}{seed_meta}",
    ]
    if not results:
        lines.append("Keine passenden Anschlusstracks gefunden.")
        return "\n".join(lines)

    for idx, res in enumerate(results, start=1):
        cand = res.candidate
        pct = f"{res.match_score * 100:.1f}%"
        bpm_txt = f"{cand.bpm:g} BPM" if cand.bpm is not None else "— BPM"
        key_txt = cand.key_camelot or "—"
        energy_txt = f"E{cand.energy}" if cand.energy is not None else "E—"
        taste_txt = f" | Taste {res.taste_score * 100:.0f}%" if res.taste_score is not None else ""
        emb_txt = "" if res.used_embedding else " [Fallback]"
        lines.append(
            f"{idx:2d}. {pct:>6} | #{cand.track_id} {_fmt_track_label(cand)} "
            f"({bpm_txt}, {key_txt}, {energy_txt}{taste_txt}){emb_txt}"
        )
    return "\n".join(lines)
