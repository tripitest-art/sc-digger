"""GPU-Worker-Client für die Job-Queue der Statusseite (Issue #332).

Der Runner läuft auf der Workstation und spricht ausschließlich HTTP mit dem Dashboard:
Job holen (``/api/jobs/claim``), Lebenszeichen senden (``/api/jobs/{id}/heartbeat``) und
Ergebnis melden (``/api/jobs/{id}/complete``). Dadurch braucht die Workstation weder die
Track-DB noch die Sammlung einzubinden; Zugangsdaten bleiben in der Umgebung.

Die eigentliche Rechenarbeit steckt nicht hier: Job-Handler (z. B. Embedding-Inferenz auf
der GPU) werden über ``handler_map`` eingehängt.
"""
from __future__ import annotations

import argparse
import inspect
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests
from requests.auth import HTTPBasicAuth

from .redact import install_redacting_logging

log = logging.getLogger("sc_digger.worker")

JobHandler = Callable[[dict[str, Any]], Any]

# Abstand der Lebenszeichen während eines laufenden Jobs. Der Server setzt hängende
# "running"-Jobs erst nach 30 bis 120 Minuten zurück (db.STALE_TIMEOUT_MINUTES); 30 s
# halten auch lange Embedding-Läufe sicher am Leben, ohne die API zu fluten.
HEARTBEAT_INTERVAL_SECONDS = 30.0

_FINISH_STATUSES = ("completed", "failed")

# VRAM-Schutz (Issue #810): verhindert OOM-Abstürze, wenn LLM-Server und GPU-Worker
# dieselbe AMD-Karte teilen.
DEFAULT_VRAM_DIR = Path("/sys/class/drm/card0/device")
DEFAULT_MIN_VRAM_GIB = 4.0
DEFAULT_UNLOAD_WAIT_S = 10.0
GIB = 1024 ** 3
_GPU_JOB_TYPES = frozenset({"cues", "embedding"})


def read_free_vram_bytes(vram_dir: Path | str = DEFAULT_VRAM_DIR) -> int | None:
    """Liest freien VRAM in Bytes aus ``mem_info_vram_{total,used}`` (AMD-sysfs).

    Fehlt eine der Dateien oder ist sie nicht als Ganzzahl lesbar, kommt ``None`` zurück
    (System ohne AMD-sysfs-VRAM-Anzeige -> Prüfung wird übersprungen). Wirft nie.
    """
    base = Path(vram_dir)
    try:
        total = int((base / "mem_info_vram_total").read_text(encoding="utf-8").strip())
        used = int((base / "mem_info_vram_used").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    if total <= 0:
        return None
    return max(0, total - used)


def unload_llama_swap(
    base_url: str,
    *,
    session: Any | None = None,
    timeout: float = 10.0,
) -> bool:
    """Entlädt laufende Modelle aus llama-swap (Issue #810).

    Probiert zuerst ``GET /unload`` (gemessen gegen llama-swap v279); bei 405 oder
    nicht-2xx folgt ``POST /api/models/unload`` als Fallback. Wirft nie.
    """
    url = str(base_url or "").strip().rstrip("/")
    if not url:
        return False
    client = session if session is not None else requests
    try:
        resp = client.get(f"{url}/unload", timeout=timeout)
        if 200 <= getattr(resp, "status_code", 0) < 300:
            return True
    except Exception as exc:  # noqa: BLE001 – Netzfehler darf Worker nicht abstürzen lassen
        log.warning("llama-swap GET /unload fehlgeschlagen: %s", exc)
    try:
        resp = client.post(f"{url}/api/models/unload", timeout=timeout)
        if 200 <= getattr(resp, "status_code", 0) < 300:
            return True
    except Exception as exc:  # noqa: BLE001
        log.warning("llama-swap POST /api/models/unload fehlgeschlagen: %s", exc)
    return False


def ensure_vram_for_job(
    *,
    min_vram_gib: float = DEFAULT_MIN_VRAM_GIB,
    vram_dir: Path | str = DEFAULT_VRAM_DIR,
    llama_swap_url: str | None = None,
    unload_wait_s: float = DEFAULT_UNLOAD_WAIT_S,
    sleep_fn: Callable[[float], None] = time.sleep,
    session: Any | None = None,
    timeout: float = 10.0,
) -> tuple[bool, str | None]:
    """Prüft freien VRAM; entlädt bei Bedarf llama-swap-Modelle und misst nach (Issue #810).

    Rückgabe ``(True, None)``, wenn genug VRAM frei ist (oder keine sysfs-Daten vorliegen),
    sonst ``(False, <Hinweis>)``.
    """
    if min_vram_gib <= 0:
        return True, None
    free = read_free_vram_bytes(vram_dir)
    if free is None:
        return True, None

    needed = int(float(min_vram_gib) * GIB)
    if free >= needed:
        return True, None

    log.warning(
        "Wenig freier VRAM (%.2f GiB frei, benötigt %.1f GiB)",
        free / GIB,
        min_vram_gib,
    )
    if llama_swap_url:
        log.info("Entlade laufende llama-swap-Modelle vor GPU-Job …")
        unload_llama_swap(llama_swap_url, session=session, timeout=timeout)
        if unload_wait_s > 0:
            sleep_fn(unload_wait_s)
        free_after = read_free_vram_bytes(vram_dir)
        if free_after is not None:
            free = free_after
            if free >= needed:
                log.info("VRAM nach Entladen frei: %.2f GiB", free / GIB)
                return True, None

    hinweis = f"Zu wenig freier VRAM ({free / GIB:.2f} GiB frei, benötigt {min_vram_gib:.1f} GiB)"
    return False, hinweis


def _hinweis_aus_antwort(response: Any) -> str | None:
    """Liest das Feld ``warning`` aus der Antwort auf ``/complete``, ohne je zu werfen.

    Der Server meldet damit „Ergebnis angenommen, aber nicht übernommen“ (Regel 7). Alles,
    was nicht sauber JSON mit einem String ist, gilt als „kein Hinweis“.
    """
    try:
        daten = response.json()
    except Exception:  # noqa: BLE001 – kaputte Antwort soll das Melden nicht kippen
        return None
    if not isinstance(daten, dict):
        return None
    hinweis = daten.get("warning")
    return hinweis if isinstance(hinweis, str) and hinweis.strip() else None


def _default_worker_id() -> str:
    """Kennung aus Hostname und PID – nur für Anmeldung und Logzeilen, kein Geheimnis."""
    return f"{socket.gethostname()}-{os.getpid()}"


class JobWorkerClient:
    """HTTP-Client für die Job-Queue-REST-API."""

    def __init__(
        self,
        api_url: str,
        password: str,
        worker_id: str | None = None,
        timeout: float = 10.0,
    ):
        if not api_url:
            raise ValueError("api_url ist leer")
        self.api_url = api_url.rstrip("/")
        self.password = password
        self.worker_id = worker_id or _default_worker_id()
        self.timeout = timeout
        # Eine Session für alle Aufrufe: spart Verbindungsaufbau beim Pollen.
        self._session = requests.Session()
        self._session.auth = HTTPBasicAuth(self.worker_id, self.password)

    def _post(self, path: str, payload: dict[str, Any] | None = None) -> requests.Response:
        return self._session.post(
            f"{self.api_url}{path}", json=payload or {}, timeout=self.timeout
        )

    def get_job_audio(self, job_id: int) -> bytes:
        """Lädt die Audiodatei des Jobs über ``GET /api/jobs/{job_id}/audio``.

        Gibt die Rohdaten zurück. HTTP- und Verbindungsfehler werden durchgereicht;
        eine abgelehnte Anmeldung (401) wird wie beim Claim als RuntimeError gemeldet.
        """
        response = self._session.get(
            f"{self.api_url}/api/jobs/{int(job_id)}/audio", timeout=self.timeout
        )
        if response.status_code == 401:
            raise RuntimeError("Job-API hat die Anmeldung abgelehnt (401)")
        response.raise_for_status()
        return response.content

    def claim_job(self, job_type: str | None = None) -> dict | None:
        """Beansprucht den nächsten Job. Gibt Job-Dict oder None zurück.

        Verbindungsfehler und HTTP-Fehler werden durchgereicht; eine abgelehnte Anmeldung
        (401) wird als RuntimeError gemeldet, damit der Lauf nicht still leer pollt.
        """
        payload: dict[str, Any] = {}
        if job_type:
            payload["job_type"] = job_type
        response = self._post("/api/jobs/claim", payload)
        if response.status_code == 401:
            raise RuntimeError("Job-API hat die Anmeldung abgelehnt (401)")
        response.raise_for_status()
        data = response.json()
        job = data.get("job") if isinstance(data, dict) else None
        return job if isinstance(job, dict) else None

    def heartbeat(self, job_id: int) -> bool:
        """Meldet Lebenszeichen für einen laufenden Job. True bei 200, sonst False.

        Wirft nie: ein verlorenes Lebenszeichen soll den Job nicht abbrechen, das
        Ergebnis wird trotzdem gemeldet.
        """
        try:
            response = self._post(f"/api/jobs/{int(job_id)}/heartbeat")
            return response.status_code == 200
        except Exception as exc:  # noqa: BLE001 – Netzfehler dürfen den Lauf nicht beenden
            log.debug("Heartbeat für Job %s fehlgeschlagen: %s", job_id, exc)
            return False

    def release_job(self, job_id: int, *, error: str | None = None) -> bool:
        """Stellt einen laufenden Job auf ``pending`` zurück (z. B. VRAM voll, #810).

        Wirft nie bei Netzfehlern.
        """
        try:
            payload: dict[str, Any] = {}
            if error is not None:
                payload["error"] = error
            response = self._post(f"/api/jobs/{int(job_id)}/release", payload)
            return response.status_code == 200
        except Exception as exc:  # noqa: BLE001 – Netzfehler dürfen den Lauf nicht beenden
            log.warning("Job %s konnte nicht zurückgestellt werden: %s", job_id, exc)
            return False

    def complete_job(
        self,
        job_id: int,
        status: str,
        result: dict | None = None,
        error: str | None = None,
    ) -> bool:
        """Meldet das Ergebnis (``completed`` oder ``failed``). True bei 200, sonst False.

        Wirft nie bei Netzfehlern; ein ungültiger Status ist ein Programmierfehler und
        wird als ValueError gemeldet.
        """
        if status not in _FINISH_STATUSES:
            raise ValueError(f"status muss eine von {_FINISH_STATUSES} sein, nicht {status!r}")
        try:
            response = self._post(
                f"/api/jobs/{int(job_id)}/complete",
                {"status": status, "result": result, "error": error},
            )
            if response.status_code == 200:
                # Regel 7: Der Server kann das Ergebnis angenommen und trotzdem nicht übernommen
                # haben (z. B. unbrauchbares Embedding). Der Hinweis gehört ins Log der
                # Workstation, sonst fällt der fehlende Vektor nur auf dem Server auf.
                hinweis = _hinweis_aus_antwort(response)
                if hinweis:
                    log.warning("Job %s: %s", job_id, hinweis)
                return True
            return False
        except Exception as exc:  # noqa: BLE001 – Netzfehler dürfen den Lauf nicht beenden
            log.warning("Ergebnis für Job %s konnte nicht gemeldet werden: %s", job_id, exc)
            return False


def execute_job(job: dict, handler_map: dict[str, Any] | None = None) -> dict:
    """Führt einen Job anhand seines ``job_type`` aus.

    Rückgabe: ``{"status": "completed", "result": ...}`` oder
    ``{"status": "failed", "error": ...}``. Fehler des Handlers werden gefangen und als
    ``failed`` zurückgegeben – der Worker soll an einem kaputten Track nicht sterben.
    """
    job_type = str(job.get("job_type") or "")
    payload = job.get("payload")
    if not isinstance(payload, dict):
        payload = {}

    handler = (handler_map or {}).get(job_type)
    if handler is None:
        return {"status": "failed", "error": f"Kein Handler für Job-Typ {job_type!r}"}

    try:
        return {"status": "completed", "result": handler(payload)}
    except Exception as exc:  # noqa: BLE001 – Job-Fehler gehört ins Ergebnis, nicht in den Absturz
        log.warning("Job %s (%s) fehlgeschlagen: %s", job.get("id"), job_type, exc)
        return {"status": "failed", "error": str(exc) or exc.__class__.__name__}


def _with_job_id(job: dict) -> dict:
    """Job mit ``payload["job_id"] = job["id"]``, wenn der Payload keine ``job_id`` trägt.

    Der Server legt die ``job_id`` nicht in den Payload, die Handler brauchen sie aber für
    ``GET /api/jobs/{id}/audio``. Ohne Payload-Objekt oder ohne id bleibt der Job unverändert.
    """
    payload = job.get("payload")
    job_id = job.get("id")
    if isinstance(payload, dict) and payload.get("job_id") is None and job_id is not None:
        return {**job, "payload": {**payload, "job_id": job_id}}
    return job


def _heartbeat_until_stopped(client: JobWorkerClient, job_id: int, stop: threading.Event) -> None:
    """Sendet Lebenszeichen, bis ``stop`` gesetzt wird; erster Schlag nach einem Intervall."""
    while not stop.wait(HEARTBEAT_INTERVAL_SECONDS):
        if not client.heartbeat(job_id):
            log.debug("Heartbeat für Job %s wurde nicht bestätigt", job_id)


def _sleep(seconds: float, stop_event: Any | None) -> None:
    """Pause, die ein ``threading.Event`` zum sofortigen Abbruch nutzen kann."""
    if seconds <= 0:
        return
    if stop_event is not None:
        stop_event.wait(seconds)
    else:
        time.sleep(seconds)


def run_worker_loop(
    client: JobWorkerClient,
    job_type: str | None = None,
    poll_interval: float = 5.0,
    max_jobs: int | None = None,
    handler_map: dict[str, Any] | None = None,
    stop_event: Any | None = None,
    idle_exit_s: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    vram_guard: Callable[[dict[str, Any]], tuple[bool, str | None]] | None = None,
) -> int:
    """Hauptschleife: Jobs holen, ausführen, Status melden.

    Ohne Job wird ``poll_interval`` gewartet (Backoff bei leerer Queue und bei
    Netzfehlern). ``max_jobs`` beendet die Schleife nach so vielen gemeldeten Jobs
    (auch ``failed`` zählt – sonst liefe ``--once`` bei einem kaputten Job endlos).
    ``stop_event`` ist ein ``threading.Event``-kompatibles Objekt für sauberes Stoppen.
    Ohne ``handler_map`` kommt das Standard-Mapping aus ``cue_infer.build_handler_map`` mit
    dem Cue-Handler zum Einsatz.
    ``idle_exit_s`` beendet die Schleife, wenn so viele Sekunden lang kein Job vergeben wurde
    (leere Queue oder Server nicht erreichbar); nach jedem vergebenen Job beginnt die Frist
    neu. So endet der Runner auf der per Wake-on-LAN geweckten Workstation von selbst und das
    Idle-Skript kann den PC herunterfahren. ``None``: kein Eigen-Ende.
    Rückgabe: Anzahl der Jobs mit gemeldetem Endstatus.
    """
    handled = 0
    interval = max(0.0, float(poll_interval))
    last_job_at = clock()

    def idle_expired() -> bool:
        return idle_exit_s is not None and clock() - last_job_at >= idle_exit_s

    if handler_map is None:
        from .cue_infer import build_handler_map

        handler_map = build_handler_map(client)

    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if max_jobs is not None and handled >= max_jobs:
            break

        try:
            job = client.claim_job(job_type=job_type)
        except Exception as exc:  # noqa: BLE001 – Server kurz weg: warten, nicht sterben
            log.warning("Job-Abruf fehlgeschlagen: %s", exc)
            _sleep(interval, stop_event)
            if idle_expired():
                log.info("Leerlauf seit %.0f s, Runner beendet sich", idle_exit_s)
                break
            continue

        if not job:
            _sleep(interval, stop_event)
            if idle_expired():
                log.info("Leerlauf seit %.0f s, Runner beendet sich", idle_exit_s)
                break
            continue

        job_id = job.get("id")
        if job_id is None:
            log.warning("Job ohne id übersprungen: %s", job)
            _sleep(interval, stop_event)
            continue

        last_job_at = clock()

        # VRAM-Schutz (Issue #810): Reicht der Platz auch nach Entladen nicht, Job zurück auf
        # pending statt failed verbrennen und Lauf beenden (nächster Weckruf greift dann).
        if vram_guard is not None:
            vram_ok, vram_reason = vram_guard(job)
            if not vram_ok:
                log.warning(
                    "Job %s (%s) zurückgestellt (%s) – Worker beendet Lauf",
                    job_id,
                    job.get("job_type"),
                    vram_reason or "VRAM voll",
                )
                client.release_job(job_id, error=vram_reason)
                break

        # Erstes Lebenszeichen sofort: der Job steht nach dem Claim auf "running", und
        # der Server setzt ihn sonst nach seinem Timeout wieder auf "pending".
        client.heartbeat(job_id)
        stop_heartbeat = threading.Event()
        heartbeat_thread = threading.Thread(
            target=_heartbeat_until_stopped,
            args=(client, job_id, stop_heartbeat),
            name=f"heartbeat-{job_id}",
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            outcome = execute_job(_with_job_id(job), handler_map)
        finally:
            stop_heartbeat.set()
            heartbeat_thread.join(timeout=1.0)

        if client.complete_job(
            job_id,
            outcome["status"],
            result=outcome.get("result"),
            error=outcome.get("error"),
        ):
            handled += 1
            log.info("Job %s (%s): %s", job_id, job.get("job_type"), outcome["status"])
            # Die Frist läuft ab dem Ende des Jobs, nicht ab seinem Beginn: ein langer Job
            # darf den Runner nicht gleich nach dem Abschluss beenden.
            last_job_at = clock()
        else:
            # Nicht gezählt: der Job bleibt serverseitig "running" und wird nach dem
            # Timeout erneut freigegeben. Ein neuer Claim würde ihn nur doppelt starten.
            log.warning(
                "Job %s: Ergebnis konnte nicht gemeldet werden, wird beim nächsten Lauf "
                "erneut beansprucht",
                job_id,
            )
            _sleep(interval, stop_event)

    return handled


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m sc_digger.worker",
        description="GPU-Worker für die Job-Queue der sc-digger-Statusseite.",
    )
    parser.add_argument("--api-url", required=True, help="Basis-URL des Dashboards")
    parser.add_argument(
        "--password",
        default=os.environ.get("SC_DIGGER_WEB_PASSWORD"),
        help="Dashboard-Passwort (Standard: Umgebungsvariable SC_DIGGER_WEB_PASSWORD)",
    )
    parser.add_argument("--worker-id", default=None, help="Kennung dieses Runners im Log")
    parser.add_argument("--job-type", default=None, help="Nur Jobs dieses Typs beanspruchen")
    parser.add_argument(
        "--embedder",
        choices=("maest", "mfcc", "none"),
        default="maest",
        help="Embedder für embedding-Jobs: maest (GPU, torch+transformers), mfcc (Fallback), "
        "none (nur Cue-Jobs); Standard: maest",
    )
    parser.add_argument(
        "--cue-engine",
        choices=("allin1", "local"),
        default="allin1",
        help="Engine für cues-Jobs: allin1 (GPU, all-in-one mit beat_this), local (librosa, "
        "Rückfall); fehlt allin1, nutzt der Worker local; Standard: allin1",
    )
    parser.add_argument(
        "--stems",
        action="store_true",
        help="Demucs-Stems im allin1-Cue-Job auswerten (Fake-Drop, Breakdown-Art); Standard: aus",
    )
    parser.add_argument("--poll-interval", type=float, default=5.0, help="Pause bei leerer Queue")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Genau einen Job bearbeiten und beenden",
    )
    parser.add_argument(
        "--idle-exit",
        type=float,
        default=None,
        metavar="SEKUNDEN",
        help="Beenden, wenn so lange kein Job vergeben wurde (Standard: nie)",
    )
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP-Timeout in Sekunden")
    parser.add_argument(
        "--min-vram-gib",
        type=float,
        default=DEFAULT_MIN_VRAM_GIB,
        help="Mindest-VRAM in GiB vor GPU-Jobs (0 = Prüfung aus; Standard: 4.0)",
    )
    parser.add_argument(
        "--llama-swap-url",
        default=os.environ.get("SC_DIGGER_LLAMA_SWAP_URL"),
        help="Basis-URL von llama-swap zum Entladen bei VRAM-Mangel (Standard: SC_DIGGER_LLAMA_SWAP_URL)",
    )
    parser.add_argument(
        "--vram-dir",
        default=str(DEFAULT_VRAM_DIR),
        help="sysfs-Verzeichnis mit mem_info_vram_{total,used} (Standard: /sys/class/drm/card0/device)",
    )
    parser.add_argument(
        "--unload-wait",
        type=float,
        default=DEFAULT_UNLOAD_WAIT_S,
        help="Wartezeit in Sekunden nach llama-swap-Unload vor erneuter Messung (Standard: 10)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug-Logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI-Einstieg: pollt die Job-API, bis ``--once`` erfüllt ist oder Strg+C kommt."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    install_redacting_logging(logging.DEBUG if args.verbose else logging.INFO)

    if not args.password:
        print(
            "Fehler: kein Passwort. --password setzen oder SC_DIGGER_WEB_PASSWORD füllen.",
            file=sys.stderr,
        )
        return 2

    client = JobWorkerClient(
        args.api_url, password=args.password, worker_id=args.worker_id, timeout=args.timeout
    )

    # Cue- und Embedding-Jobs brauchen die Audiodatei per HTTP; die Handler werden mit
    # diesem Client gebunden.
    from . import embeddings
    from .cue_infer import CueEngineUnavailable, build_handler_map, select_cue_engine

    # Ohne all-in-one (z. B. Umgebung ohne allin1_infer) soll der Runner trotzdem Cue-Jobs
    # abarbeiten; die lokale Analyse ist schlechter, aber besser als liegen gebliebene Jobs.
    try:
        infer_fn, cue_engine = select_cue_engine(args.cue_engine, stems=args.stems)
    except CueEngineUnavailable as exc:
        log.warning("Cue-Engine allin1 nicht verfügbar, nutze die lokale Analyse: %s", exc)
        infer_fn, cue_engine = select_cue_engine("local")
    log.info("Cue-Engine: %s", cue_engine)
    # Nur all-in-one liefert Stems; beim Rückfall auf local bleibt die Auswertung aus,
    # auch wenn --stems gesetzt ist. Das Log zeigt, was wirklich läuft.
    log.info("Stem-Auswertung: %s", "an" if args.stems and cue_engine == "allin1" else "aus")

    selection = None
    try:
        selection = embeddings.select_embedder(args.embedder)
    except embeddings.EmbedderUnavailable as exc:
        log.warning("Embedding-Jobs abgeschaltet: %s", exc)

    job_type = args.job_type
    if selection is not None:
        embedder, embedding_model = selection
        handler_map = build_handler_map(
            client, infer_fn, embedder=embedder, embedding_model=embedding_model
        )
    else:
        handler_map = build_handler_map(client, infer_fn)
        # Ohne Embedding-Handler würde der Worker Embedding-Jobs als "Kein Handler" auf
        # failed setzen; sie sollen stattdessen pending bleiben, bis ein Embedder da ist.
        if not job_type:
            job_type = "cues"

    stop_event = threading.Event()
    # idle_exit_s / vram_guard nur mitgeben, wenn konfiguriert: Attrappen von run_worker_loop in
    # Tests ohne diese Parameter laufen weiter.
    loop_extra: dict[str, Any] = {}
    if args.idle_exit is not None:
        loop_extra["idle_exit_s"] = args.idle_exit
    has_vram_file = (Path(args.vram_dir) / "mem_info_vram_total").is_file()
    try:
        sig = inspect.signature(run_worker_loop)
        accepts_vram_guard = "vram_guard" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_vram_guard = False
    if args.min_vram_gib > 0 and accepts_vram_guard and (args.llama_swap_url or has_vram_file):
        def _vram_guard(job: dict[str, Any]) -> tuple[bool, str | None]:
            if str(job.get("job_type") or "") not in _GPU_JOB_TYPES:
                return True, None
            return ensure_vram_for_job(
                min_vram_gib=args.min_vram_gib,
                vram_dir=args.vram_dir,
                llama_swap_url=args.llama_swap_url,
                unload_wait_s=args.unload_wait,
                timeout=args.timeout,
            )

        loop_extra["vram_guard"] = _vram_guard
    try:
        processed = run_worker_loop(
            client,
            job_type=job_type,
            poll_interval=args.poll_interval,
            max_jobs=1 if args.once else None,
            handler_map=handler_map,
            stop_event=stop_event,
            **loop_extra,
        )
    except KeyboardInterrupt:
        stop_event.set()
        log.info("Abbruch durch Strg+C")
        return 130

    log.info("%d Job(s) bearbeitet", processed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
