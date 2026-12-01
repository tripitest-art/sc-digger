"""Statusseite: sammelt die Kennzahlen aus State- und Track-Datenbank, ohne zu schreiben."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..models import Config
from ..redact import redact
from ..stats import DigestStats, calculate_stats
from .workstation import WorkstationRun, read_state

DEFAULT_MAX_HOURS_SINCE_RUN = 36
HEARTBEAT_ACTIVE_SECONDS = 300


def change_badge(previous: int | float | None, current: int | float) -> dict[str, str]:
    """Vergleich mit der Vorperiode.

    previous None oder <= 0  -> {"direction": "none", "text": "–"}
    current > previous       -> {"direction": "up",   "text": "▲ +<p> %"}
    current < previous       -> {"direction": "down", "text": "▼ −<p> %"}   (Minuszeichen U+2212)
    gleich                   -> {"direction": "flat", "text": "● 0 %"}
    <p> = round(abs(current - previous) / previous * 100), ganze Zahl. Wirft nicht.
    """
    if previous is None or previous <= 0:
        return {"direction": "none", "text": "–"}
    if current > previous:
        pct = round(abs(current - previous) / previous * 100)
        return {"direction": "up", "text": f"▲ +{pct} %"}
    if current < previous:
        pct = round(abs(current - previous) / previous * 100)
        return {"direction": "down", "text": f"▼ −{pct} %"}
    return {"direction": "flat", "text": "● 0 %"}


WEEKLY_CHART_LABELS = ("gescannt", "Inbox", "abgelehnt", "Likes", "Dislikes")


def weekly_chart_bars(stats: DigestStats | None) -> list[dict[str, Any]]:
    """Balken des Wochen-Digests als SVG-Koordinaten (Grundlinie y=96, max. 78 px hoch).

    Dieselbe Reihenfolge und denselben Wertevorrat wie render_stats_chart; leer ohne Daten.
    """
    if stats is None:
        return []
    values = (stats.tracks_scanned, stats.tracks_inbox, stats.tracks_rejected,
              stats.likes, stats.dislikes)
    maximum = max(values, default=0)
    if maximum <= 0:
        return []
    bars: list[dict[str, Any]] = []
    for index, (label, value) in enumerate(zip(WEEKLY_CHART_LABELS, values)):
        height = round(78 * value / maximum)
        bars.append({
            "label": label,
            "value": value,
            "x": 12 + index * 62,
            "y": 96 - height,
            "height": height,
        })
    return bars


@dataclass
class RunInfo:
    finished_at: str        # wie in der runs-Tabelle ("YYYY-MM-DD HH:MM:SS", UTC)
    mode: str
    ok: bool
    found: int
    error: str | None       # bereits mit redact() bereinigt


ALERT_LABELS: dict[str, str] = {
    "discover": "Täglicher Lauf",
    "sc_login": "SoundCloud-Login",
    "disk": "Speicherplatz",
    "api_schema": "SoundCloud-API-Felder",
    "rekordbox_import": "Rekordbox-Rückkanal",
    "availability_watch": "Verfügbarkeits-Wächter",
    "backup": "Sicherung",
    "audit": "Übernommen-Abgleich",
    "taste": "Taste-Score",
    "scout": "Store-Scout",
    "kaufliste": "Kaufliste",
    "workstation": "KI-Workstation",
    "check": "On-Demand-Check",
    "playlist": "Playlist-Prüfung",
    "similar": "Ähnliche Tracks",
    "intake": "Eingangsordner",
    "nachbearbeitung": "Nachbearbeitung",
    "rekordbox_xml": "Rekordbox-XML",
}


@dataclass
class AlertInfo:
    mode: str            # Schlüssel ohne Präfix "alert:", z. B. "sc_login"
    label: str           # ALERT_LABELS[mode], unbekannte Modi: der Modus selbst
    since: str | None    # finished_at des jüngsten schlechten Laufs, sonst None
    error: str | None    # dessen Fehlertext, mit redact() bereinigt; leer oder fehlt -> None


@dataclass
class JobQueueSummary:
    pending: int = 0
    running: int = 0
    completed: int = 0
    failed: int = 0
    last_heartbeat_at: str | None = None  # Zeitstempel des jüngsten updated_at unter status='running' oder 'completed'
    workstation_active: bool = False      # True, wenn ein running-Job einen Heartbeat innerhalb der letzten 5 Minuten (300 s) hat

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VersionInfo:
    commit: str | None = None       # Kurz-Hash, von update.sh nach erfolgreichem Rauchtest geschrieben
    deployed_at: str | None = None  # ISO-8601 UTC

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StatusSnapshot:
    generated_at: str
    runs: list[RunInfo] = field(default_factory=list)        # letzte 10 Läufe ALLER Modi, neueste zuerst (ORDER BY id DESC)
    last_discover: RunInfo | None = None                    # neuester Lauf mit mode == "discover"
    last_discover_age_hours: float | None = None            # auf 0,1 gerundet
    healthy: bool = False
    alert_active: bool = False                              # health_state: key "alert:discover" == "1"
    alerts: list[AlertInfo] = field(default_factory=list)   # alle aktiven Alarme (health_state "alert:<modus>" == "1")
    inbox_total: int = 0                                    # Zeilen in tracks mit status = 'inbox' (gesamt)
    stats: DigestStats | None = None
    job_summary: JobQueueSummary | None = None              # Job-Queue der KI-Workstation (jobs-Tabelle)
    version: VersionInfo = field(default_factory=VersionInfo)  # zuletzt von update.sh deployter Stand
    workstation: WorkstationRun | None = None               # letzter Start-Versuch der KI-Workstation (Issue #628)

    def to_dict(self) -> dict[str, Any]:
        """JSON-fähig (asdict); enthält alle Felder oben."""
        return asdict(self)


def _connect_readonly(path: str | Path) -> sqlite3.Connection:
    """Öffnet eine SQLite-Datei nur lesend. Fehlt sie, wirft der Aufruf sqlite3.Error."""
    uri = f"file:{Path(path).as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    row = db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _row_to_run(row: tuple) -> RunInfo:
    finished_at, mode, ok, found, error = row
    return RunInfo(
        finished_at=str(finished_at),
        mode=str(mode),
        ok=bool(ok),
        found=int(found) if found is not None else 0,
        error=redact(error) if error else None,
    )


def _read_runs(state_db_path: str | Path) -> list[RunInfo]:
    runs: list[RunInfo] = []
    try:
        with closing(_connect_readonly(state_db_path)) as db:
            if not _table_exists(db, "runs"):
                return []
            rows = db.execute(
                "SELECT finished_at, mode, ok, found, error FROM runs ORDER BY id DESC LIMIT 10"
            ).fetchall()
    except sqlite3.Error:
        return []
    runs = [_row_to_run(row) for row in rows]
    return runs


def _read_last_discover(state_db_path: str | Path) -> RunInfo | None:
    try:
        with closing(_connect_readonly(state_db_path)) as db:
            if not _table_exists(db, "runs"):
                return None
            row = db.execute(
                "SELECT finished_at, mode, ok, found, error FROM runs "
                "WHERE mode='discover' ORDER BY id DESC LIMIT 1"
            ).fetchone()
    except sqlite3.Error:
        return None
    return _row_to_run(row) if row else None


def _read_alert_active(state_db_path: str | Path) -> bool:
    try:
        with closing(_connect_readonly(state_db_path)) as db:
            if not _table_exists(db, "health_state"):
                return False
            row = db.execute(
                "SELECT value FROM health_state WHERE key='alert:discover'"
            ).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row[0] == "1")


def _read_active_alerts(state_db_path: str | Path) -> list[AlertInfo]:
    """Alle aktiven Health-Alarme (health_state 'alert:<modus>' == '1'), rein lesend.

    Zeitpunkt und Fehlertext stammen vom jüngsten schlechten Lauf des Modus (ok = 0 oder
    found = 0). Reihenfolge: bekannte Modi wie in ALERT_LABELS, danach unbekannte alphabetisch.
    Fehlt die DB oder eine Tabelle oder ist sie defekt: [] ohne Ausnahme, keine neue Datei.
    """
    try:
        with closing(_connect_readonly(state_db_path)) as db:
            if not _table_exists(db, "health_state"):
                return []
            modes = [
                str(key)[len("alert:"):]
                for (key,) in db.execute(
                    "SELECT key FROM health_state WHERE key LIKE 'alert:%' AND value='1'"
                ).fetchall()
            ]
            has_runs = _table_exists(db, "runs")
            bad: dict[str, tuple[Any, Any]] = {}
            if has_runs:
                for mode in modes:
                    row = db.execute(
                        "SELECT finished_at, error FROM runs "
                        "WHERE mode=? AND (ok=0 OR found=0) ORDER BY id DESC LIMIT 1",
                        (mode,),
                    ).fetchone()
                    if row:
                        bad[mode] = (row[0], row[1])
    except sqlite3.Error:
        return []

    known = [m for m in ALERT_LABELS if m in modes]
    unknown = sorted(set(modes) - set(ALERT_LABELS))
    alerts: list[AlertInfo] = []
    for mode in known + unknown:
        finished_at, error = bad.get(mode, (None, None))
        alerts.append(
            AlertInfo(
                mode=mode,
                label=ALERT_LABELS.get(mode, mode),
                since=str(finished_at) if finished_at else None,
                error=redact(error) if error else None,
            )
        )
    return alerts


def _read_inbox_total(track_db_path: str | Path) -> int:
    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "tracks"):
                return 0
            row = db.execute(
                "SELECT COUNT(*) FROM tracks WHERE status='inbox'"
            ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0]) if row else 0


def _age_hours(finished_at: str, now: datetime) -> float | None:
    try:
        parsed = datetime.strptime(finished_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
    return round((now - parsed).total_seconds() / 3600.0, 1)


def _parse_db_timestamp(value: Any) -> datetime | None:
    """Liest einen SQLite-CURRENT_TIMESTAMP ("YYYY-MM-DD HH:MM:SS", UTC); Unlesbares -> None."""
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _read_job_summary(track_db_path: str | Path, now: datetime) -> JobQueueSummary:
    """Zählt die jobs-Tabelle der Track-DB je Status und bestimmt das jüngste Lebenszeichen.

    Rein lesend; fehlt die Tabelle, die Datei oder schlägt die Abfrage fehl, kommt eine leere
    Zusammenfassung zurück (keine Exception, keine neue Datei).
    """
    try:
        with closing(_connect_readonly(track_db_path)) as db:
            if not _table_exists(db, "jobs"):
                return JobQueueSummary()
            counts = {
                str(status): int(count)
                for status, count in db.execute(
                    "SELECT status, COUNT(*) FROM jobs GROUP BY status"
                ).fetchall()
            }
            heartbeat_rows = db.execute(
                "SELECT status, updated_at FROM jobs WHERE status IN ('running', 'completed')"
            ).fetchall()
    except sqlite3.Error:
        return JobQueueSummary()

    summary = JobQueueSummary(
        pending=counts.get("pending", 0),
        running=counts.get("running", 0),
        completed=counts.get("completed", 0),
        failed=counts.get("failed", 0),
    )

    newest: tuple[str, datetime] | None = None
    for _status, value in heartbeat_rows:
        parsed = _parse_db_timestamp(value)
        if parsed is not None and (newest is None or parsed > newest[1]):
            newest = (str(value), parsed)
    if newest is not None:
        summary.last_heartbeat_at = newest[0]

    # Ein laufender Job mit frischem updated_at zeigt, dass die Workstation gerade arbeitet.
    # Das Intervall ist bewusst dasselbe wie beim Browser-Refresh der Statusseite (60 s) mal fünf.
    for status, value in heartbeat_rows:
        if status != "running":
            continue
        parsed = _parse_db_timestamp(value)
        if parsed is not None and (now - parsed).total_seconds() <= HEARTBEAT_ACTIVE_SECONDS:
            summary.workstation_active = True
            break

    return summary


def _read_version(state_db_path: str | Path) -> VersionInfo:
    """Liest version.json neben der State-DB (von update.sh nach dem Rauchtest geschrieben).

    Fehlt die Datei (Autodeploy nie gelaufen, manueller Checkout) oder ist sie kaputt: leere
    VersionInfo, keine Exception.
    """
    path = Path(state_db_path).parent / "version.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return VersionInfo()
    if not isinstance(data, dict):
        return VersionInfo()
    return VersionInfo(commit=data.get("commit"), deployed_at=data.get("deployed_at"))


def collect_status(cfg: Config, *, days: int = 7, now: datetime | None = None) -> StatusSnapshot:
    """Liest cfg["state"]["db_path"] (runs, health_state) und cfg["state"]["track_db_path"] (tracks, jobs).

    - now: Standard datetime.now(timezone.utc); alle Zeiten der DB sind UTC.
    - healthy = last_discover.ok und Alter <= cfg["health"]["max_hours_since_run"] (Standard 36)
      und kein aktiver Alarm; ohne Lauf False.
    - stats = calculate_stats(track_db, state_db, days=days). calculate_stats legt fehlende Dateien über
      sqlite3.connect an: deshalb nur aufrufen, wenn BEIDE Dateien existieren, sonst DigestStats(days=days).
    - Datenbanken nur lesend öffnen (sqlite3.connect("file:...?mode=ro", uri=True)); fehlt eine Datei,
      ist sie defekt oder fehlt eine Tabelle: Nullen/leere Listen, KEINE Exception, KEINE neue Datei.
    - Fehlertexte aus der DB laufen noch einmal durch sc_digger.redact.redact().
    """
    if now is None:
        now = datetime.now(timezone.utc)

    state_db_path = cfg["state"]["db_path"]
    track_db_path = cfg["state"]["track_db_path"]

    runs = _read_runs(state_db_path)
    last_discover = _read_last_discover(state_db_path)
    alert_active = _read_alert_active(state_db_path)
    alerts = _read_active_alerts(state_db_path)
    inbox_total = _read_inbox_total(track_db_path)
    job_summary = _read_job_summary(track_db_path, now)

    age = _age_hours(last_discover.finished_at, now) if last_discover else None

    max_hours = float(
        (cfg.raw.get("health") or {}).get("max_hours_since_run", DEFAULT_MAX_HOURS_SINCE_RUN)
    )
    healthy = bool(
        last_discover
        and last_discover.ok
        and age is not None
        and age <= max_hours
        and not alert_active
    )

    if Path(state_db_path).exists() and Path(track_db_path).exists():
        stats = calculate_stats(track_db_path, state_db_path, days=days)
    else:
        stats = DigestStats(days=days)

    return StatusSnapshot(
        generated_at=now.strftime("%Y-%m-%d %H:%M:%S"),
        runs=runs,
        last_discover=last_discover,
        last_discover_age_hours=age,
        healthy=healthy,
        alert_active=alert_active,
        alerts=alerts,
        inbox_total=inbox_total,
        stats=stats,
        job_summary=job_summary,
        version=_read_version(state_db_path),
        workstation=read_state(cfg, now=now),
    )
