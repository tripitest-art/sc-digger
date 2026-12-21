"""Unabhängige Validierung des Taste-Score-Modells (Issue #840).

Misst die Vorhersagegüte rein lesend auf zwei unabhängigen Splits:
- zeitlicher Split (`temporal`) ohne Duplikat-Leakage über `sc_id` oder `fingerprint`
- Artist-Split (`unseen_artists`) für unbekannte Artists
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from .embeddings import unpack_vector
from .taste import MIN_SAMPLES_PER_CLASS, train_taste_model

if TYPE_CHECKING:
    from .db import TrackDB


@dataclass(frozen=True)
class EvalSplitResult:
    """Ergebnis eines einzelnen Train/Test-Splits (zeitlich oder nach unbekannten Artists)."""

    name: str                        # "temporal" | "unseen_artists"
    ok: bool                         # False, wenn Train oder Test zu klein/einklassig ist
    reason: str                      # "" wenn ok, sonst deutschsprachiger Grund
    train_pos: int
    train_neg: int
    test_pos: int
    test_neg: int
    precision_at_10: float | None    # Anteil Positiver in Top min(10, n_test)
    precision_at_50: float | None    # Anteil Positiver in Top min(50, n_test)
    roc_auc: float | None            # 0.0..1.0 (Mann-Whitney-U / Trapezregel), None wenn not ok
    pr_auc: float | None             # Average Precision 0.0..1.0, None wenn not ok
    baseline_positive_rate: float | None  # test_pos / (test_pos + test_neg)


@dataclass(frozen=True)
class TasteEvalReport:
    """Gesamtauswertung des Taste-Modells auf Basis der Track-DB (rein lesend)."""

    embedding_model: str | None
    total_tracks: int                # alle nicht-rejected Tracks in der DB
    embedded_tracks: int             # Tracks mit Embedding im dominanten Modell
    coverage: float                  # embedded_tracks / total_tracks (0.0 wenn total_tracks == 0)
    labeled_pos: int                 # eindeutige positive Beispiele (nach Duplikat-Gruppierung)
    labeled_neg: int                 # eindeutige negative Beispiele (nach Duplikat-Gruppierung)
    temporal: EvalSplitResult
    unseen_artists: EvalSplitResult

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisierbares Dictionary mit allen Kennzahlen."""
        return asdict(self)


@dataclass(frozen=True)
class _LabeledTrack:
    track_id: int
    model: str
    vector: list[float]
    label: int
    sc_id: int | None
    fingerprint: str
    artist_norm: str
    sort_ts: str


@dataclass(frozen=True)
class _TrackGroup:
    rep_track_id: int
    vector: list[float]
    label: int
    artist_norm: str
    sort_ts: str


@dataclass(frozen=True)
class _ArtistBucket:
    key: tuple[str, str]
    items: tuple[_TrackGroup, ...]
    pos: int
    neg: int

    @property
    def size(self) -> int:
        return len(self.items)


def _collect_labeled_tracks(db: TrackDB) -> tuple[str | None, list[_LabeledTrack]]:
    """Liest bewertete Tracks mit Embedding nach den Regeln von `taste.training_data`."""
    rows = db.db.execute(
        """
        SELECT t.id, t.feedback, t.adopted_at, t.rb_rating, t.sc_id,
               t.fingerprint, t.artist,
               COALESCE(sf.updated_at, t.adopted_at, t.created_at, '') AS sort_ts,
               e.model, e.vector, sf.value AS sc_value,
               EXISTS(
                   SELECT 1 FROM tracks a
                   WHERE a.sc_id = t.sc_id AND a.adopted_at IS NOT NULL
               ) AS sc_adopted
        FROM tracks t
        JOIN track_embeddings e ON t.id = e.track_id
        LEFT JOIN sc_feedback sf ON sf.sc_id = t.sc_id
        WHERE e.vector IS NOT NULL
        ORDER BY t.id ASC
        """
    ).fetchall()

    qualified: list[_LabeledTrack] = []
    model_counter: Counter[str] = Counter()

    for row in rows:
        feedback = row["feedback"]
        adopted_at = row["adopted_at"]
        rb_rating = row["rb_rating"]
        sc_value = row["sc_value"]
        sc_adopted = bool(row["sc_adopted"])

        is_pos = (
            (adopted_at is not None)
            or (rb_rating is not None and rb_rating >= 4)
            or (feedback == "like")
            or (sc_value == "like")
            or sc_adopted
        )
        if is_pos:
            label = 1
        elif feedback == "dislike" or sc_value == "dislike":
            label = 0
        else:
            continue

        model = str(row["model"])
        vector = unpack_vector(row["vector"])
        sc_id = int(row["sc_id"]) if row["sc_id"] is not None else None
        fingerprint = str(row["fingerprint"] or "").strip()
        artist_norm = str(row["artist"] or "").strip().lower()
        sort_ts = str(row["sort_ts"] or "")

        qualified.append(
            _LabeledTrack(
                track_id=int(row["id"]),
                model=model,
                vector=vector,
                label=label,
                sc_id=sc_id,
                fingerprint=fingerprint,
                artist_norm=artist_norm,
                sort_ts=sort_ts,
            )
        )
        model_counter[model] += 1

    if not qualified:
        return None, []

    dominant_model = min(model_counter.keys(), key=lambda m: (-model_counter[m], m))
    filtered = [item for item in qualified if item.model == dominant_model]
    return dominant_model, filtered


def _dominant_embedding_model_fallback(db: TrackDB) -> str | None:
    """Bestimmt das häufigste Embedding-Modell, falls noch keine bewerteten Tracks vorliegen."""
    rows = db.db.execute(
        """
        SELECT e.model, COUNT(*) AS cnt
        FROM tracks t
        JOIN track_embeddings e ON t.id = e.track_id
        WHERE COALESCE(t.status, '') != 'rejected' AND e.vector IS NOT NULL
        GROUP BY e.model
        """
    ).fetchall()
    if not rows:
        return None
    best = min(rows, key=lambda r: (-int(r["cnt"]), str(r["model"])))
    return str(best["model"])


def _group_duplicates(items: list[_LabeledTrack]) -> list[_TrackGroup]:
    """Fasst Duplikate (gleiche `sc_id` oder gleicher nicht-leerer `fingerprint`) zusammen."""
    n = len(items)
    if n == 0:
        return []

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by_sc_id: dict[int, int] = {}
    by_fp: dict[str, int] = {}
    for idx, item in enumerate(items):
        if item.sc_id is not None:
            if item.sc_id in by_sc_id:
                union(by_sc_id[item.sc_id], idx)
            else:
                by_sc_id[item.sc_id] = idx
        if item.fingerprint:
            if item.fingerprint in by_fp:
                union(by_fp[item.fingerprint], idx)
            else:
                by_fp[item.fingerprint] = idx

    components: dict[int, list[_LabeledTrack]] = {}
    for idx, item in enumerate(items):
        root = find(idx)
        components.setdefault(root, []).append(item)

    groups: list[_TrackGroup] = []
    for members in components.values():
        ordered = sorted(members, key=lambda m: (m.sort_ts == "", m.sort_ts, m.track_id))
        rep = ordered[0]
        # Positiv gewinnt immer, auch innerhalb einer Duplikat-Gruppe.
        label = 1 if any(m.label == 1 for m in ordered) else 0
        artist_norm = rep.artist_norm or next((m.artist_norm for m in ordered if m.artist_norm), "")
        groups.append(
            _TrackGroup(
                rep_track_id=rep.track_id,
                vector=rep.vector,
                label=label,
                artist_norm=artist_norm,
                sort_ts=rep.sort_ts,
            )
        )
    return groups


def _split_temporal(
    groups: list[_TrackGroup], test_ratio: float
) -> tuple[list[_TrackGroup], list[_TrackGroup]]:
    ordered = sorted(groups, key=lambda g: (g.sort_ts, g.rep_track_id))
    n = len(ordered)
    if n < 2:
        return ordered, []
    n_test = min(n - 1, max(1, round(n * test_ratio)))
    return ordered[:-n_test], ordered[-n_test:]


def _split_unseen_artists(
    groups: list[_TrackGroup], test_ratio: float
) -> tuple[list[_TrackGroup], list[_TrackGroup]]:
    by_artist: dict[tuple[str, str], list[_TrackGroup]] = {}
    for g in groups:
        key = ("artist", g.artist_norm) if g.artist_norm else ("track", str(g.rep_track_id))
        by_artist.setdefault(key, []).append(g)

    if len(by_artist) < 2:
        return list(groups), []

    buckets = [
        _ArtistBucket(
            key=key,
            items=tuple(items),
            pos=sum(1 for g in items if g.label == 1),
            neg=sum(1 for g in items if g.label == 0),
        )
        for key, items in sorted(by_artist.items(), key=lambda kv: kv[0])
    ]

    n = len(groups)
    total_pos = sum(b.pos for b in buckets)
    total_neg = n - total_pos
    target_test = min(n - 1, max(1, round(n * test_ratio)))
    target_test_pos = target_test * (total_pos / n)
    target_test_neg = target_test * (total_neg / n)
    min_pos_req = min(MIN_SAMPLES_PER_CLASS, total_pos)
    min_neg_req = min(MIN_SAMPLES_PER_CLASS, total_neg)

    remaining = list(buckets)
    test_buckets: list[_ArtistBucket] = []
    test_count = 0
    test_pos = 0
    test_neg = 0

    while len(test_buckets) < len(buckets) - 1 and test_count < target_test:
        candidates = [b for b in remaining if (n - test_count - b.size) >= 1]
        if not candidates:
            break

        def _score_candidate(b: _ArtistBucket) -> tuple[int, int, float, tuple[str, str]]:
            rem_train_pos = total_pos - (test_pos + b.pos)
            rem_train_neg = total_neg - (test_neg + b.neg)
            train_starved = 1 if (rem_train_pos < min_pos_req or rem_train_neg < min_neg_req) else 0
            overshoot = max(0, (test_count + b.size) - target_test) if test_count > 0 else 0
            class_dist = abs((test_pos + b.pos) - target_test_pos) + abs((test_neg + b.neg) - target_test_neg)
            return (train_starved, overshoot, class_dist, b.key)

        best = min(candidates, key=_score_candidate)
        has_both_classes = (test_pos > 0 or total_pos == 0) and (test_neg > 0 or total_neg == 0)
        if test_count > 0 and has_both_classes and abs((test_count + best.size) - target_test) > abs(test_count - target_test):
            break

        test_buckets.append(best)
        remaining.remove(best)
        test_count += best.size
        test_pos += best.pos
        test_neg += best.neg

    test_keys = {b.key for b in test_buckets}
    train_groups = [g for b in buckets if b.key not in test_keys for g in b.items]
    test_groups = [g for b in test_buckets for g in b.items]
    return train_groups, test_groups


def _precision_at_k(scored: list[tuple[float, int]], k: int) -> float:
    ordered = sorted(scored, key=lambda item: -item[0])
    top = ordered[: min(k, len(ordered))]
    return sum(label for _, label in top) / len(top)


def _roc_auc(scored: list[tuple[float, int]]) -> float | None:
    ordered = sorted(scored, key=lambda item: item[0])
    n = len(ordered)
    n_pos = sum(label for _, label in ordered)
    n_neg = n - n_pos
    if n_pos == 0 or n_neg == 0:
        return None

    rank_sum_pos = 0.0
    i = 0
    while i < n:
        j = i + 1
        while j < n and ordered[j][0] == ordered[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        pos_in_tie = sum(ordered[idx][1] for idx in range(i, j))
        rank_sum_pos += pos_in_tie * avg_rank
        i = j

    u = rank_sum_pos - (n_pos * (n_pos + 1)) / 2.0
    return u / (n_pos * n_neg)


def _pr_auc(scored: list[tuple[float, int]]) -> float | None:
    ordered = sorted(scored, key=lambda item: -item[0])
    n_pos = sum(label for _, label in ordered)
    if n_pos == 0:
        return None

    ap = 0.0
    tp = 0
    seen = 0
    i = 0
    n = len(ordered)
    while i < n:
        j = i + 1
        while j < n and ordered[j][0] == ordered[i][0]:
            j += 1
        pos_in_tie = sum(ordered[idx][1] for idx in range(i, j))
        seen += j - i
        tp += pos_in_tie
        if pos_in_tie > 0:
            ap += (tp / seen) * (pos_in_tie / n_pos)
        i = j
    return ap


def _evaluate_split(
    name: str,
    train_groups: list[_TrackGroup],
    test_groups: list[_TrackGroup],
    *,
    epochs: int,
    lr: float,
    l2: float,
) -> EvalSplitResult:
    train_pos = sum(1 for g in train_groups if g.label == 1)
    train_neg = len(train_groups) - train_pos
    test_pos = sum(1 for g in test_groups if g.label == 1)
    test_neg = len(test_groups) - test_pos
    n_test = len(test_groups)
    baseline = (test_pos / n_test) if n_test > 0 else None

    if train_pos < MIN_SAMPLES_PER_CLASS or train_neg < MIN_SAMPLES_PER_CLASS:
        return EvalSplitResult(
            name=name,
            ok=False,
            reason=(
                f"zu wenige Trainingsbeispiele: {train_pos} positiv, {train_neg} negativ "
                f"(mindestens {MIN_SAMPLES_PER_CLASS} je Klasse)"
            ),
            train_pos=train_pos,
            train_neg=train_neg,
            test_pos=test_pos,
            test_neg=test_neg,
            precision_at_10=None,
            precision_at_50=None,
            roc_auc=None,
            pr_auc=None,
            baseline_positive_rate=baseline,
        )

    if n_test == 0:
        return EvalSplitResult(
            name=name,
            ok=False,
            reason="Test-Split ist leer",
            train_pos=train_pos,
            train_neg=train_neg,
            test_pos=0,
            test_neg=0,
            precision_at_10=None,
            precision_at_50=None,
            roc_auc=None,
            pr_auc=None,
            baseline_positive_rate=None,
        )

    if test_pos == 0 or test_neg == 0:
        return EvalSplitResult(
            name=name,
            ok=False,
            reason=f"Test-Split ist einklassig ({test_pos} positiv, {test_neg} negativ)",
            train_pos=train_pos,
            train_neg=train_neg,
            test_pos=test_pos,
            test_neg=test_neg,
            precision_at_10=None,
            precision_at_50=None,
            roc_auc=None,
            pr_auc=None,
            baseline_positive_rate=baseline,
        )

    try:
        model = train_taste_model(
            [(g.vector, g.label) for g in train_groups],
            epochs=epochs,
            lr=lr,
            l2=l2,
        )
        scored = [(model.score(g.vector), g.label) for g in test_groups]
    except ValueError as exc:
        return EvalSplitResult(
            name=name,
            ok=False,
            reason=str(exc),
            train_pos=train_pos,
            train_neg=train_neg,
            test_pos=test_pos,
            test_neg=test_neg,
            precision_at_10=None,
            precision_at_50=None,
            roc_auc=None,
            pr_auc=None,
            baseline_positive_rate=baseline,
        )

    return EvalSplitResult(
        name=name,
        ok=True,
        reason="",
        train_pos=train_pos,
        train_neg=train_neg,
        test_pos=test_pos,
        test_neg=test_neg,
        precision_at_10=_precision_at_k(scored, 10),
        precision_at_50=_precision_at_k(scored, 50),
        roc_auc=_roc_auc(scored),
        pr_auc=_pr_auc(scored),
        baseline_positive_rate=baseline,
    )


def evaluate_taste(
    db: TrackDB,
    *,
    test_ratio: float = 0.2,
    epochs: int = 500,
    lr: float = 0.1,
    l2: float = 0.01,
) -> TasteEvalReport:
    """Evaluiert das Taste-Modell rein lesend (ändert weder DB noch gespeichertes Modell).

    - Label-Regeln identisch zu `taste.training_data` (Positiv gewinnt immer).
    - Duplikate (gleiche `sc_id` oder identischer nicht-leerer `fingerprint`) werden vor dem
      Split zu einer Gruppe zusammengefasst, sodass derselbe Track nie in Train und Test landet.
    - Zeitlicher Split (`temporal`): Gruppen sortiert nach
      `COALESCE(sc_feedback.updated_at, tracks.adopted_at, tracks.created_at)` und `tracks.id`;
      die letzten `max(1, round(n * test_ratio))` Gruppen bilden den Test-Split.
    - Artist-Split (`unseen_artists`): deterministischer Grouped Split nach
      `LOWER(TRIM(artist))` (ohne Zufallszahlen, Tracks ohne Artist bilden eigene Gruppen),
      sodass kein Artist in Train und Test gleichzeitig vorkommt.
    - Trainiert jeweils mit `taste.train_taste_model(...)` auf dem Train-Split und misst auf
      dem Test-Split. Bei `test_ratio <= 0` oder `>= 1` wird `ValueError` geworfen.
    """
    if isinstance(test_ratio, bool) or not math.isfinite(test_ratio) or test_ratio <= 0.0 or test_ratio >= 1.0:
        raise ValueError(f"test_ratio muss zwischen 0 und 1 liegen (erhalten: {test_ratio!r})")

    total_tracks = int(
        db.db.execute(
            "SELECT COUNT(*) FROM tracks WHERE COALESCE(status, '') != 'rejected'"
        ).fetchone()[0]
    )

    dominant_model, labeled_tracks = _collect_labeled_tracks(db)
    if dominant_model is None:
        dominant_model = _dominant_embedding_model_fallback(db)

    if dominant_model is not None:
        embedded_tracks = int(
            db.db.execute(
                """
                SELECT COUNT(DISTINCT t.id)
                FROM tracks t
                JOIN track_embeddings e ON t.id = e.track_id
                WHERE COALESCE(t.status, '') != 'rejected'
                  AND e.model = ?
                  AND e.vector IS NOT NULL
                """,
                (dominant_model,),
            ).fetchone()[0]
        )
    else:
        embedded_tracks = 0

    coverage = (embedded_tracks / total_tracks) if total_tracks > 0 else 0.0

    groups = _group_duplicates(labeled_tracks)
    labeled_pos = sum(1 for g in groups if g.label == 1)
    labeled_neg = len(groups) - labeled_pos

    temp_train, temp_test = _split_temporal(groups, test_ratio)
    temporal_res = _evaluate_split(
        "temporal", temp_train, temp_test, epochs=epochs, lr=lr, l2=l2
    )

    art_train, art_test = _split_unseen_artists(groups, test_ratio)
    artist_res = _evaluate_split(
        "unseen_artists", art_train, art_test, epochs=epochs, lr=lr, l2=l2
    )

    return TasteEvalReport(
        embedding_model=dominant_model,
        total_tracks=total_tracks,
        embedded_tracks=embedded_tracks,
        coverage=coverage,
        labeled_pos=labeled_pos,
        labeled_neg=labeled_neg,
        temporal=temporal_res,
        unseen_artists=artist_res,
    )


def _format_split(title: str, split: EvalSplitResult) -> list[str]:
    lines = [
        f"  {title} ({split.name}):",
        f"    Train: {split.train_pos}+ / {split.train_neg}- | Test: {split.test_pos}+ / {split.test_neg}-",
    ]
    if split.ok:
        lines.append(
            f"    ROC-AUC: {split.roc_auc:.3f} | PR-AUC: {split.pr_auc:.3f} | "
            f"Baseline (Positiv-Rate): {split.baseline_positive_rate:.3f}"
        )
        lines.append(
            f"    Precision@10: {split.precision_at_10:.3f} | Precision@50: {split.precision_at_50:.3f}"
        )
    else:
        lines.append(f"    Nicht auswertbar: {split.reason}")
    return lines


def format_taste_eval(report: TasteEvalReport) -> str:
    """Menschenlesbare deutschsprachige Zusammenfassung für CLI-Ausgabe."""
    model_str = report.embedding_model or "keins"
    lines = [
        "Taste-Evaluation (rein lesend):",
        f"  Embedding-Modell: {model_str}",
        f"  Abdeckung: {report.embedded_tracks}/{report.total_tracks} Tracks ({report.coverage * 100:.1f} %)",
        f"  Beispiele (nach Duplikat-Gruppierung): {report.labeled_pos} positiv, {report.labeled_neg} negativ",
    ]
    lines.extend(_format_split("Zeitlicher Split", report.temporal))
    lines.extend(_format_split("Unbekannte Artists", report.unseen_artists))
    return "\n".join(lines)
