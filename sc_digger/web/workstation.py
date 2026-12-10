"""Logik für einen Workstation-Lauf: Knopf im Dashboard und Weckruf beim Einreihen.

Zustandsdatei lesen/schreiben, Sperrzeit (Cooldown) überwachen und den Wake-Proxy anfragen,
wenn Cue- oder Embedding-Jobs in der Job-Queue warten. Beide Wege — der Knopf auf der
Statusseite (``start_run``) und der Weckruf direkt nach dem Einreihen eines Jobs
(``request_wake_in_background``) — teilen sich diese Logik, denselben Cooldown und dieselbe
Zustandsdatei. Die Wake-Adresse steht nie im Repo und erscheint nie in Antworten, Logmeldungen
oder Fehlern.
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..gpu_wake import WAKE_TIMEOUT_S, count_pending_jobs, wake_workstation
from ..models import Config
from ..redact import redact

log = logging.getLogger("sc_digger.web.workstation")

DEFAULT_COOLDOWN_S = 300

# Wie lange der Prozess beim Beenden auf einen noch laufenden Weckruf wartet: länger als der
# HTTP-Timeout des Weckrufs, damit jeder Versuch vorher zu einem Ende kommt.
WAKE_EXIT_GRACE_S = WAKE_TIMEOUT_S + 10.0

# Ein Weckruf gleichzeitig pro Prozess: beim Einreihen vieler Jobs (Backfill, Nachtlauf)
# stünden sonst mehrere Threads vor der Zustandsdatei und schickten alle einen Weckruf los,
# bevor der erste den Cooldown hinterlegt hat.
_inflight = threading.Lock()

# Laufende Weckruf-Threads dieses Prozesses; der atexit-Haken wartet beim Beenden auf sie.
_pending: set[threading.Thread] = set()
_pending_lock = threading.Lock()


@dataclass(frozen=True)
class WorkstationRun:
    started_at: str | None      # ISO-8601 UTC des letzten Starts, None = nie gestartet
    status: str                 # "unbekannt" | "gestartet" | "keine-jobs" | "fehler"
    pending: int | None         # gezählte offene Jobs (Cues, Embeddings) beim letzten Klick
    error: str | None           # Klartext, redigiert; None ohne Fehler

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def read_state(cfg: Config, *, now: datetime | None = None) -> WorkstationRun:
    """Liest cfg["state"]["gpu_wake_state"]; fehlende oder kaputte Datei -> WorkstationRun(None, "unbekannt", None, None).

    Legt nichts an, wirft nie.
    """
    try:
        raw_state = cfg["state"] if hasattr(cfg, "__getitem__") else getattr(cfg, "raw", {}).get("state", {})
        if not isinstance(raw_state, dict):
            return WorkstationRun(None, "unbekannt", None, None)
        path_str = raw_state.get("gpu_wake_state")
        if not path_str:
            return WorkstationRun(None, "unbekannt", None, None)
        path = Path(path_str)
        if not path.is_file():
            return WorkstationRun(None, "unbekannt", None, None)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return WorkstationRun(None, "unbekannt", None, None)
        err = data.get("error")
        return WorkstationRun(
            started_at=data.get("started_at"),
            status=str(data.get("status") or "unbekannt"),
            pending=data.get("pending"),
            error=redact(err) if err else None,
        )
    except Exception:
        return WorkstationRun(None, "unbekannt", None, None)


def _write_state(cfg: Config, run: WorkstationRun) -> None:
    """Schreibt den Zustand atomar in die konfigurierte Zustandsdatei."""
    try:
        raw_state = cfg["state"] if hasattr(cfg, "__getitem__") else getattr(cfg, "raw", {}).get("state", {})
        if not isinstance(raw_state, dict):
            return
        path_str = raw_state.get("gpu_wake_state")
        if not path_str:
            return
        path = Path(path_str)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(run.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        log.warning("Zustandsdatei konnte nicht geschrieben werden: %s", exc)


def wake_url_of(cfg: Config) -> str | None:
    """cfg["gpu_wake"].get("wake_url") oder die Umgebungsvariable SC_DIGGER_WAKE_URL (diese gewinnt), sonst None."""
    env = os.environ.get("SC_DIGGER_WAKE_URL")
    if env:
        return env
    try:
        raw_gpu = cfg["gpu_wake"] if hasattr(cfg, "__getitem__") else getattr(cfg, "raw", {}).get("gpu_wake", {})
        if isinstance(raw_gpu, dict):
            url = raw_gpu.get("wake_url")
            if url:
                return str(url)
    except Exception:
        pass
    return None


def _raw_section(cfg: Config, name: str) -> dict:
    """Abschnitt aus cfg.raw (leeres Dict, wenn er fehlt oder kein Dict ist); wirft nie."""
    try:
        section = cfg[name] if hasattr(cfg, "__getitem__") else getattr(cfg, "raw", {}).get(name, {})
    except Exception:
        return {}
    return section if isinstance(section, dict) else {}


def _as_bool(value: Any) -> bool:
    """Bool aus YAML/JSON; die Strings „false“, „nein“, „aus“, „0“ zählen als aus."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "nein", "no", "aus", "off")
    return bool(value)


def cooldown_s_of(cfg: Config) -> int:
    """Sperrzeit in Sekunden aus ``gpu_wake.cooldown_s``; fehlend oder unbrauchbar: Standard 300."""
    raw_gpu = _raw_section(cfg, "gpu_wake")
    try:
        if "cooldown_s" in raw_gpu:
            return int(raw_gpu["cooldown_s"])
    except (ValueError, TypeError):
        return DEFAULT_COOLDOWN_S
    return DEFAULT_COOLDOWN_S


def trigger_on_enqueue(cfg: Config) -> bool:
    """Wecken beim Einreihen laut ``gpu_wake.trigger_on_enqueue`` (Standard: an)."""
    raw_gpu = _raw_section(cfg, "gpu_wake")
    if "trigger_on_enqueue" in raw_gpu:
        return _as_bool(raw_gpu["trigger_on_enqueue"])
    return True


def _is_cooling_down(state: WorkstationRun, cooldown_s: int, now: datetime) -> bool:
    """Prüft, ob der letzte erfolgreiche Start jünger als die Sperrzeit ist."""
    if state.status != "gestartet" or not state.started_at:
        return False
    if cooldown_s <= 0:
        return False
    try:
        started_dt = datetime.fromisoformat(state.started_at.replace("Z", "+00:00"))
        if started_dt.tzinfo is None:
            started_dt = started_dt.replace(tzinfo=timezone.utc)
        now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        elapsed = (now_utc - started_dt).total_seconds()
        return elapsed < cooldown_s
    except Exception:
        return False


def request_wake(cfg: Config, *, post: Callable[..., Any] | None = None,
                 now: datetime | None = None) -> tuple[int, dict]:
    """(HTTP-Status, JSON-Body) für einen Weckversuch — gemeinsame Logik beider Wege.

    Prüft Wake-Adresse und Sperrzeit (``gpu_wake.cooldown_s``), zählt die offenen Jobs der
    Typen ``cues``/``embedding`` und schickt nur dann einen Weckruf an den Proxy. Schreibt die
    Zustandsdatei nur bei Erfolg, bei Fehlschlag des Weckrufs und bei „keine Jobs“.
    """
    now_utc = now if now is not None else datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    # 1. Wake-Adresse prüfen: ohne Zieladresse wird kein Weckversuch unternommen.
    wake_url = wake_url_of(cfg)
    if not wake_url:
        return 502, {"error": "kein Wake-Proxy konfiguriert"}

    # 2. Sperrzeit (Cooldown): schützt vor Doppelstarts während des Kaltstarts der Workstation.
    state = read_state(cfg, now=now_utc)
    cooldown_s = cooldown_s_of(cfg)

    if _is_cooling_down(state, cooldown_s, now_utc):
        return 409, {"error": "lauf aktiv", "started_at": state.started_at}

    # 3. Job-Queue prüfen: sind keine offenen Jobs (Cues, Embeddings) da, bleibt die Workstation aus.
    track_db_path = cfg["state"]["track_db_path"]
    pending = count_pending_jobs(track_db_path, None)
    if pending == 0:
        new_state = WorkstationRun(started_at=None, status="keine-jobs", pending=0, error=None)
        _write_state(cfg, new_state)
        return 200, {"status": "keine-jobs", "pending": 0, "started_at": None}

    # 4. Weckruf an den Proxy senden.
    started_iso = now_utc.isoformat()
    ok = wake_workstation(wake_url, post=post)
    if ok:
        new_state = WorkstationRun(started_at=started_iso, status="gestartet", pending=pending, error=None)
        _write_state(cfg, new_state)
        return 202, {"status": "gestartet", "pending": pending, "started_at": started_iso}
    else:
        err_msg = "Workstation konnte nicht geweckt werden"
        new_state = WorkstationRun(started_at=started_iso, status="fehler", pending=pending, error=err_msg)
        _write_state(cfg, new_state)
        return 502, {"error": err_msg, "pending": pending}


def start_run(cfg: Config, *, post: Callable[..., Any] | None = None,
              now: datetime | None = None) -> tuple[int, dict]:
    """(HTTP-Status, JSON-Body) für POST /api/gpu-wake (Knopf auf der Statusseite)."""
    return request_wake(cfg, post=post, now=now)


def _join_pending(timeout: float) -> bool:
    """Wartet bis zu ``timeout`` s auf alle Weckruf-Threads; True, wenn danach keiner mehr läuft."""
    ende = time.monotonic() + max(0.0, timeout)
    with _pending_lock:
        threads = list(_pending)
    for thread in threads:
        thread.join(timeout=max(0.0, ende - time.monotonic()))
    with _pending_lock:
        return not _pending


def wait_for_pending_wakes(timeout: float = WAKE_EXIT_GRACE_S) -> bool:
    """Wartet auf laufende Weckrufe dieses Prozesses (für Aufrufer, die das Ende abwarten wollen)."""
    return _join_pending(timeout)


def _flush_wakes_at_exit() -> None:
    """Hält den Prozess bis zum Ende eines laufenden Weckrufs an — sonst geht der POST verloren.

    Kurzlebige Läufe (CLI ``embed-backfill``, Intake) enden unmittelbar nach dem Einreihen; ein
    Daemon-Thread stirbt dabei, bevor die Anfrage den Prozess verlässt, und der Job wartet still
    auf den nächsten Timer-Slot. Der Haken wartet deshalb vor dem Prozessende auf den Weckruf.
    """
    if _join_pending(WAKE_EXIT_GRACE_S):
        return
    log.warning(
        "Weckruf beim Prozessende nicht abgeschlossen; der Timer weckt als Sicherheitsnetz"
    )


atexit.register(_flush_wakes_at_exit)


def request_wake_in_background(cfg: Config, *, post: Callable[..., Any] | None = None,
                               now: datetime | None = None) -> threading.Thread | None:
    """Stößt den Weckruf in einem Daemon-Thread an und gibt den Thread zurück (None: kein Start).

    Gedacht für den Aufruf direkt nach dem Einreihen eines Cue- oder Embedding-Jobs: das
    Einreihen antwortet sofort, die Kaltstart-Latenz der Workstation (35 bis 50 s) läuft im
    Hintergrund. Der Thread ist ein Daemon, damit ein hängender Proxy den Prozess nicht festhält;
    der atexit-Haken ``_flush_wakes_at_exit`` wartet beim Beenden auf ihn, damit der POST auch
    aus einem kurzlebigen Prozess noch rausgeht. Kein Start bei
    ``gpu_wake.trigger_on_enqueue: false``, ohne Wake-Adresse oder wenn in diesem Prozess schon
    ein Weckruf unterwegs ist (der Cooldown greift erst, wenn der erste Versuch die Zustandsdatei
    geschrieben hat). Wirft nie: jeder Fehler bleibt eine Warnung im Log.
    """
    if not trigger_on_enqueue(cfg):
        return None
    if not wake_url_of(cfg):
        log.debug("Kein Wake-Proxy konfiguriert, kein Weckruf beim Einreihen")
        return None
    if not _inflight.acquire(blocking=False):
        log.info("Weckruf läuft bereits, kein zweiter beim Einreihen")
        return None

    thread: threading.Thread

    def _run() -> None:
        try:
            status, body = request_wake(cfg, post=post, now=now)
            log.info("Weckruf beim Einreihen: HTTP %s, Status %s", status, body.get("status", "-"))
        except Exception as exc:
            log.warning("Weckruf beim Einreihen fehlgeschlagen (%s)", type(exc).__name__)
        finally:
            with _pending_lock:
                _pending.discard(thread)
            _inflight.release()

    thread = threading.Thread(target=_run, name="gpu-wake-enqueue", daemon=True)
    with _pending_lock:
        _pending.add(thread)
    try:
        thread.start()
    except Exception as exc:
        with _pending_lock:
            _pending.discard(thread)
        _inflight.release()
        log.warning("Weckruf beim Einreihen nicht gestartet (%s)", type(exc).__name__)
        return None
    return thread

