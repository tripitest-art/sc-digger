"""Statistik- und Trend-Radar-Aggregation für die Web-Oberfläche (Issue #658, #801)."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ..redact import redact
from ..stats import calculate_stats
from ..trends import (
    calculate_artist_trends,
    calculate_tag_trends,
    calculate_track_growth,
)

MIN_DAYS = 1
MAX_DAYS = 365

# Halboffene BPM-Bänder [min_bpm, max_bpm) mit ASCII-Bindestrich (Vertrag #801).
BPM_BAENDER: tuple[tuple[str, float | None, float | None], ...] = (
    ("<150", None, 150.0),
    ("150-154", 150.0, 155.0),
    ("155-159", 155.0, 160.0),
    ("160-164", 160.0, 165.0),
    ("165+", 165.0, None),
)
BPM_BAND_LABELS: tuple[str, ...] = tuple(band for band, _, _ in BPM_BAENDER)
_VALID_RESOLUTIONS = ("tag", "woche")
_RASTER_MAX_KEYS = 8


def _check_days(days: int) -> None:
    """Prüft das Zeitfenster in Tagen; wirft ValueError außerhalb 1..365."""
    if not isinstance(days, int) or isinstance(days, bool) or days < MIN_DAYS or days > MAX_DAYS:
        raise ValueError(
            f"Zeitfenster muss zwischen {MIN_DAYS} und {MAX_DAYS} Tagen liegen."
        )


def _fenster(days: int, jetzt: datetime | None) -> tuple[datetime, str, str]:
    """Berechnet Bezugszeitpunkt, Fenstergrenze und Vorperiodengrenze (rollierend wie calculate_stats)."""
    now = jetzt if jetzt is not None else datetime.now()
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    prev_cutoff = (now - timedelta(days=2 * days)).strftime("%Y-%m-%d %H:%M:%S")
    return now, cutoff, prev_cutoff


def _ro_connect(path: str | Path) -> sqlite3.Connection | None:
    """Öffnet eine vorhandene SQLite-Datei rein lesend (mode=ro); fehlt sie, kommt None."""
    p = Path(path)
    if not p.is_file():
        return None
    uri = f"file:{p.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _hat_tabelle(db: sqlite3.Connection, name: str) -> bool:
    """Prüft, ob die Tabelle in der geöffneten SQLite-Datenbank existiert."""
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _bpm_band(bpm: float | int | None) -> str | None:
    """Ordnet einen BPM-Wert einem der fünf Bänder zu; fehlende/ungültige Werte liefern None."""
    if bpm is None or isinstance(bpm, bool):
        return None
    try:
        wert = float(bpm)
    except (TypeError, ValueError):
        return None
    if wert <= 0:
        return None
    for label, lo, hi in BPM_BAENDER:
        if (lo is None or wert >= lo) and (hi is None or wert < hi):
            return label
    return None


def collect_statistics(
    track_db_path: str | Path,
    state_db_path: str | Path,
    *,
    days: int = 7,
) -> dict[str, Any]:
    """{"days": days,
        "funnel": {"runs_total", "runs_ok", "tracks_scanned", "tracks_inbox", "tracks_rejected",
                   "likes", "dislikes", "later", "top_artists"},
        "trends": {"artists": [{"name", "growth_rate", "delta"}],
                   "tracks": [{"artist", "title", "growth_rate", "delta_likes"}],
                   "tags":   [{"tag", "growth_rate", "delta"}]}}

    ValueError bei days < MIN_DAYS oder > MAX_DAYS.
    Fehlende DB-Dateien: leere Werte, kein Fehler (calculate_stats nur aufrufen, wenn BEIDE
    Dateien existieren — sonst sqlite3.connect legt sie an).
    Trends kommen aus calculate_artist_trends / calculate_track_growth / calculate_tag_trends
    (sc_digger/trends.py), jeweils days=days, Standardgrenzen; growth_rate auf 3 Nachkommastellen
    gerundet.
    """
    if not isinstance(days, int) or isinstance(days, bool) or days < MIN_DAYS or days > MAX_DAYS:
        raise ValueError(
            f"Zeitfenster muss zwischen {MIN_DAYS} und {MAX_DAYS} Tagen liegen."
        )

    track_p = Path(track_db_path)
    state_p = Path(state_db_path)

    if track_p.is_file() and state_p.is_file():
        stats = calculate_stats(track_p, state_p, days=days)
        funnel = {
            "runs_total": stats.runs_total,
            "runs_ok": stats.runs_ok,
            "tracks_scanned": stats.tracks_scanned,
            "tracks_inbox": stats.tracks_inbox,
            "tracks_rejected": stats.tracks_rejected,
            "likes": stats.likes,
            "dislikes": stats.dislikes,
            "later": stats.later,
            "top_artists": stats.top_artists,
        }
    else:
        funnel = {
            "runs_total": 0,
            "runs_ok": 0,
            "tracks_scanned": 0,
            "tracks_inbox": 0,
            "tracks_rejected": 0,
            "likes": 0,
            "dislikes": 0,
            "later": 0,
            "top_artists": [],
        }

    if track_p.is_file():
        artist_trends = calculate_artist_trends(track_p, days=days)
        track_growth = calculate_track_growth(track_p, days=days)
        tag_trends = calculate_tag_trends(track_p, days=days)

        artists = [
            {
                "name": a.artist,
                "growth_rate": round(a.growth_rate, 3),
                "delta": a.delta_likes,
            }
            for a in artist_trends
        ]
        tracks = [
            {
                "artist": t.artist,
                "title": t.title,
                "growth_rate": round(t.growth_rate, 3),
                "delta_likes": t.delta_likes,
            }
            for t in track_growth
        ]
        tags = [
            {
                "tag": tg.tag,
                "growth_rate": round(tg.growth_rate, 3),
                "delta": int(tg.delta_engagement),
            }
            for tg in tag_trends
        ]
    else:
        artists = []
        tracks = []
        tags = []

    return {
        "days": days,
        "funnel": funnel,
        "trends": {
            "artists": artists,
            "tracks": tracks,
            "tags": tags,
        },
    }


def collect_verlauf(
    track_db_path: str | Path,
    state_db_path: str | Path,
    *,
    days: int = 7,
    resolution: str = "tag",
    jetzt: datetime | None = None,
) -> dict[str, Any]:
    """Zeitlicher Verlauf (gescannt, Inbox, Likes) je Tag oder 7-Tage-Block, rein lesend.

    Wirft ValueError bei ungültigem days (außerhalb 1..365) oder unbekannter resolution.
    Fehlende Dateien, Tabellen oder Spalten ergeben Nullen, ohne Dateien anzulegen.
    """
    _check_days(days)
    if resolution not in _VALID_RESOLUTIONS:
        raise ValueError("Auflösung muss 'tag' oder 'woche' sein.")

    now, cutoff, prev_cutoff = _fenster(days, jetzt)
    heute = now.date()

    bucket_ranges: list[tuple[date, date, str]] = []
    if resolution == "tag":
        for i in range(days - 1, -1, -1):
            tag = heute - timedelta(days=i)
            bucket_ranges.append((tag, tag, tag.strftime("%d.%m.")))
    else:
        anzahl = (days + 6) // 7
        for i in range(anzahl - 1, -1, -1):
            ende = heute - timedelta(days=7 * i)
            start = ende - timedelta(days=6)
            label = f"{start.strftime('%d.%m.')}-{ende.strftime('%d.%m.')}"
            bucket_ranges.append((start, ende, label))

    erster_tag = bucket_ranges[0][0].isoformat()
    letzter_tag = heute.isoformat()

    scan_tage: dict[str, int] = {}
    inbox_tage: dict[str, int] = {}
    likes_tage: dict[str, int] = {}
    # Die Eimer zählen ganze Kalendertage, summen und vorperiode dagegen rollierend ab jetzt
    # (wie calculate_stats); am Rand des Zeitfensters sind minimale Abweichungen gewollt.
    summen = {"gescannt": 0, "inbox": 0, "likes": 0}
    vorperiode = {"gescannt": 0, "inbox": 0, "likes": 0}

    # State-DB: gescannte Tracks aus discover-Läufen
    try:
        conn = _ro_connect(state_db_path)
    except sqlite3.Error:
        conn = None
    if conn is not None:
        with closing(conn) as db:
            try:
                if _hat_tabelle(db, "runs"):
                    for row in db.execute(
                        "SELECT substr(finished_at, 1, 10) AS tag, COALESCE(SUM(found), 0) AS n "
                        "FROM runs "
                        "WHERE mode = 'discover' "
                        "AND substr(finished_at, 1, 10) >= ? "
                        "AND substr(finished_at, 1, 10) <= ? "
                        "GROUP BY tag",
                        (erster_tag, letzter_tag),
                    ).fetchall():
                        if row["tag"]:
                            scan_tage[str(row["tag"])] = int(row["n"] or 0)

                    row = db.execute(
                        "SELECT COALESCE(SUM(found), 0) AS n FROM runs "
                        "WHERE mode = 'discover' AND finished_at > ?",
                        (cutoff,),
                    ).fetchone()
                    summen["gescannt"] = int(row["n"] or 0) if row is not None else 0

                    row = db.execute(
                        "SELECT COALESCE(SUM(found), 0) AS n FROM runs "
                        "WHERE mode = 'discover' AND finished_at > ? AND finished_at <= ?",
                        (prev_cutoff, cutoff),
                    ).fetchone()
                    vorperiode["gescannt"] = int(row["n"] or 0) if row is not None else 0
            except sqlite3.Error:
                pass

    # Track-DB: Inbox-Eingänge und Likes
    try:
        conn = _ro_connect(track_db_path)
    except sqlite3.Error:
        conn = None
    if conn is not None:
        with closing(conn) as db:
            try:
                if _hat_tabelle(db, "tracks"):
                    for row in db.execute(
                        "SELECT substr(created_at, 1, 10) AS tag, COUNT(*) AS n "
                        "FROM tracks "
                        "WHERE status = 'inbox' "
                        "AND substr(created_at, 1, 10) >= ? "
                        "AND substr(created_at, 1, 10) <= ? "
                        "GROUP BY tag",
                        (erster_tag, letzter_tag),
                    ).fetchall():
                        if row["tag"]:
                            inbox_tage[str(row["tag"])] = int(row["n"] or 0)

                    row = db.execute(
                        "SELECT COUNT(*) AS n FROM tracks "
                        "WHERE status = 'inbox' AND created_at > ?",
                        (cutoff,),
                    ).fetchone()
                    summen["inbox"] = int(row["n"] or 0) if row is not None else 0

                    row = db.execute(
                        "SELECT COUNT(*) AS n FROM tracks "
                        "WHERE status = 'inbox' AND created_at > ? AND created_at <= ?",
                        (prev_cutoff, cutoff),
                    ).fetchone()
                    vorperiode["inbox"] = int(row["n"] or 0) if row is not None else 0
            except sqlite3.Error:
                pass

            try:
                if _hat_tabelle(db, "sc_feedback"):
                    for row in db.execute(
                        "SELECT substr(updated_at, 1, 10) AS tag, COUNT(*) AS n "
                        "FROM sc_feedback "
                        "WHERE value = 'like' "
                        "AND substr(updated_at, 1, 10) >= ? "
                        "AND substr(updated_at, 1, 10) <= ? "
                        "GROUP BY tag",
                        (erster_tag, letzter_tag),
                    ).fetchall():
                        if row["tag"]:
                            likes_tage[str(row["tag"])] = int(row["n"] or 0)

                    row = db.execute(
                        "SELECT COUNT(*) AS n FROM sc_feedback "
                        "WHERE value = 'like' AND updated_at > ?",
                        (cutoff,),
                    ).fetchone()
                    summen["likes"] = int(row["n"] or 0) if row is not None else 0

                    row = db.execute(
                        "SELECT COUNT(*) AS n FROM sc_feedback "
                        "WHERE value = 'like' AND updated_at > ? AND updated_at <= ?",
                        (prev_cutoff, cutoff),
                    ).fetchone()
                    vorperiode["likes"] = int(row["n"] or 0) if row is not None else 0
            except sqlite3.Error:
                pass

    buckets: list[dict[str, Any]] = []
    for start, ende, label in bucket_ranges:
        start_iso = start.isoformat()
        ende_iso = ende.isoformat()
        buckets.append({
            "label": label,
            "bis": ende_iso,
            "gescannt": sum(v for k, v in scan_tage.items() if start_iso <= k <= ende_iso),
            "inbox": sum(v for k, v in inbox_tage.items() if start_iso <= k <= ende_iso),
            "likes": sum(v for k, v in likes_tage.items() if start_iso <= k <= ende_iso),
        })

    maxima = {
        "gescannt": max((b["gescannt"] for b in buckets), default=0),
        "inbox": max((b["inbox"] for b in buckets), default=0),
        "likes": max((b["likes"] for b in buckets), default=0),
    }

    return {
        "days": days,
        "resolution": resolution,
        "bis": letzter_tag,
        "buckets": buckets,
        "summen": summen,
        "vorperiode": vorperiode,
        "maxima": maxima,
    }


def collect_verteilungen(
    track_db_path: str | Path,
    *,
    days: int = 7,
    jetzt: datetime | None = None,
) -> dict[str, Any]:
    """BPM-, Key-, Key×BPM-Raster-, Qualitäts- und Format-Verteilungen im Zeitfenster, rein lesend.

    Wirft ValueError bei ungültigem days (außerhalb 1..365). Fehlende Dateien, Tabellen oder
    Spalten ergeben leere Listen bzw. Nullen.
    """
    _check_days(days)
    _, cutoff, _ = _fenster(days, jetzt)

    bpm_counts: dict[str, int] = {band: 0 for band in BPM_BAND_LABELS}
    key_verteilung: list[dict[str, Any]] = []
    qualitaet: list[dict[str, Any]] = []
    formate: list[dict[str, Any]] = []
    raster_spalten: list[str] = []
    raster_zeilen = list(BPM_BAND_LABELS)
    raster_werte: list[list[int]] = [[] for _ in BPM_BAND_LABELS]

    try:
        conn = _ro_connect(track_db_path)
    except sqlite3.Error:
        conn = None

    if conn is not None:
        with closing(conn) as db:
            if _hat_tabelle(db, "tracks"):
                # BPM-Verteilung
                try:
                    for row in db.execute(
                        "SELECT bpm FROM tracks WHERE created_at > ? AND bpm IS NOT NULL",
                        (cutoff,),
                    ).fetchall():
                        band = _bpm_band(row["bpm"])
                        if band is not None:
                            bpm_counts[band] += 1
                except sqlite3.Error:
                    pass

                # Key-Verteilung (Schlüsselname bewusst key_verteilung statt keys für Jinja)
                try:
                    for row in db.execute(
                        "SELECT TRIM(key_camelot) AS k, COUNT(*) AS n "
                        "FROM tracks "
                        "WHERE created_at > ? "
                        "AND key_camelot IS NOT NULL AND TRIM(key_camelot) != '' "
                        "GROUP BY k "
                        "ORDER BY n DESC, k ASC",
                        (cutoff,),
                    ).fetchall():
                        key_verteilung.append({"key": str(row["k"]), "anzahl": int(row["n"])})
                except sqlite3.Error:
                    pass

                # Key×BPM-Raster über die acht häufigsten Keys
                if key_verteilung:
                    raster_spalten = [e["key"] for e in key_verteilung[:_RASTER_MAX_KEYS]]
                    raster_werte = [[0 for _ in raster_spalten] for _ in raster_zeilen]
                    spalten_idx = {k: i for i, k in enumerate(raster_spalten)}
                    zeilen_idx = {b: i for i, b in enumerate(raster_zeilen)}
                    try:
                        for row in db.execute(
                            "SELECT bpm, TRIM(key_camelot) AS k "
                            "FROM tracks "
                            "WHERE created_at > ? "
                            "AND bpm IS NOT NULL "
                            "AND key_camelot IS NOT NULL AND TRIM(key_camelot) != ''",
                            (cutoff,),
                        ).fetchall():
                            band = _bpm_band(row["bpm"])
                            key = str(row["k"])
                            if band in zeilen_idx and key in spalten_idx:
                                raster_werte[zeilen_idx[band]][spalten_idx[key]] += 1
                    except sqlite3.Error:
                        raster_werte = [[0 for _ in raster_spalten] for _ in raster_zeilen]

                # Qualitätsverteilung (NULL zählt als "unknown")
                try:
                    for row in db.execute(
                        "SELECT COALESCE(NULLIF(TRIM(quality_status), ''), 'unknown') AS q, "
                        "COUNT(*) AS n "
                        "FROM tracks "
                        "WHERE created_at > ? "
                        "GROUP BY q "
                        "ORDER BY n DESC, q ASC",
                        (cutoff,),
                    ).fetchall():
                        qualitaet.append({"status": str(row["q"]), "anzahl": int(row["n"])})
                except sqlite3.Error:
                    pass

                # Format-Verteilung mit maximaler Bitrate
                try:
                    for row in db.execute(
                        "SELECT LOWER(TRIM(format)) AS fmt, COUNT(*) AS n, "
                        "MAX(bitrate_kbps) AS max_br "
                        "FROM tracks "
                        "WHERE created_at > ? "
                        "AND format IS NOT NULL AND TRIM(format) != '' "
                        "GROUP BY fmt "
                        "ORDER BY n DESC, fmt ASC",
                        (cutoff,),
                    ).fetchall():
                        max_br = row["max_br"]
                        bitrate = int(round(float(max_br))) if max_br is not None else None
                        formate.append({
                            "format": str(row["fmt"]),
                            "anzahl": int(row["n"]),
                            "bitrate": bitrate,
                        })
                except sqlite3.Error:
                    pass

    return {
        "days": days,
        "bpm": [{"band": band, "anzahl": bpm_counts[band]} for band in BPM_BAND_LABELS],
        "key_verteilung": key_verteilung,
        "raster": {
            "spalten": raster_spalten,
            "zeilen": raster_zeilen,
            "werte": raster_werte,
        },
        "qualitaet": qualitaet,
        "formate": formate,
    }


def collect_laeufe(
    state_db_path: str | Path,
    *,
    days: int = 7,
    jetzt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Läufe je Modus mit Erfolgsquote und letztem Fehler im Zeitfenster, rein lesend.

    Sortiert nach Anzahl der Läufe absteigend, bei Gleichstand alphabetisch nach Modus.
    Wirft ValueError bei ungültigem days (außerhalb 1..365).
    """
    _check_days(days)
    _, cutoff, _ = _fenster(days, jetzt)

    try:
        conn = _ro_connect(state_db_path)
    except sqlite3.Error:
        return []
    if conn is None:
        return []

    nach_modus: dict[str, dict[str, Any]] = {}
    with closing(conn) as db:
        try:
            if not _hat_tabelle(db, "runs"):
                return []
            rows = db.execute(
                "SELECT mode, ok, error FROM runs "
                "WHERE finished_at > ? AND mode IS NOT NULL "
                "ORDER BY finished_at DESC, rowid DESC",
                (cutoff,),
            ).fetchall()
        except sqlite3.Error:
            return []

    for row in rows:
        mode = str(row["mode"]).strip()
        if not mode:
            continue
        eintrag = nach_modus.get(mode)
        if eintrag is None:
            eintrag = {
                "mode": mode,
                "laeufe": 0,
                "ok": 0,
                "hat_fehler": False,
                "letzter_fehler": None,
            }
            nach_modus[mode] = eintrag
        eintrag["laeufe"] += 1
        if row["ok"]:
            eintrag["ok"] += 1
        elif not eintrag["hat_fehler"]:
            eintrag["hat_fehler"] = True
            raw_err = row["error"]
            eintrag["letzter_fehler"] = redact(str(raw_err)) if raw_err else None

    ergebnis = [
        {
            "mode": e["mode"],
            "laeufe": e["laeufe"],
            "ok": e["ok"],
            "quote": round(e["ok"] / e["laeufe"], 3),
            "letzter_fehler": e["letzter_fehler"],
        }
        for e in nach_modus.values()
    ]
    ergebnis.sort(key=lambda e: (-e["laeufe"], e["mode"]))
    return ergebnis
