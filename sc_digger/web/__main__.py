"""Startbefehl der Statusseite: python -m sc_digger.web [--config ...] [--host ...] [--port ...]."""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import uvicorn

from ..heartbeat import HeartbeatThread
from ..models import Config
from ..redact import RedactingFilter, install_redacting_logging
from .app import FailureTracker, create_app

# Uvicorn legt diese Logger erst beim Serverstart in configure_logging() mit propagate=False und
# eigenen Handlern an; ein Filter am Root-Logger erreicht ihre Zeilen nie.
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


def attach_redaction_to_uvicorn_loggers() -> list[str]:
    """Hängt je einen RedactingFilter an uvicorn, uvicorn.error und uvicorn.access.

    Filter auf dem Logger-Objekt überleben Uvicorns configure_logging(), weil dort nur
    Handler gesetzt werden. Kein doppelter Filter, wenn sie schon dran sind.
    Rückgabe: die Namen der Logger, an denen jetzt ein RedactingFilter hängt.
    """
    attached: list[str] = []
    for name in _UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactingFilter) for f in logger.filters):
            logger.addFilter(RedactingFilter())
        attached.append(name)
    return attached


def main(argv: list[str] | None = None) -> int:
    install_redacting_logging(logging.INFO)
    # Vor uvicorn.run(), damit schon die erste Zugriffszeile maskiert wird.
    attach_redaction_to_uvicorn_loggers()
    parser = argparse.ArgumentParser(prog="python -m sc_digger.web")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)

    password = os.environ.get("SC_DIGGER_WEB_PASSWORD")
    if not password:
        print(
            "Fehler: Umgebungsvariable SC_DIGGER_WEB_PASSWORD ist nicht gesetzt. "
            "Der Webserver startet ohne Passwort nicht.",
            file=sys.stderr,
        )
        return 2

    cfg = Config.load(args.config)
    # Login-Sperre standardmäßig an; "0" schaltet sie ab. Hinter einem Proxy (Caddy) ist der
    # Socket-Peer für alle Clients gleich, dann zählt mit TRUST_PROXY=1 die Adresse aus
    # X-Forwarded-For.
    limit_on = os.environ.get("SC_DIGGER_WEB_RATE_LIMIT", "1").strip() != "0"
    options: dict = {
        "login_limit": FailureTracker() if limit_on else None,
        "trust_proxy": os.environ.get("SC_DIGGER_WEB_TRUST_PROXY", "").strip() == "1",
    }
    # Editor nur, wenn eine lokale Override-Datei konfiguriert ist; sonst bleibt er wie bisher aus.
    local_env = os.environ.get("SC_DIGGER_CONFIG_LOCAL")
    if local_env:
        app = create_app(cfg, password=password, base_path=Path(args.config),
                         local_path=Path(local_env), **options)
    else:
        app = create_app(cfg, password=password, **options)
    # Lebenszeichen für den Container-Healthcheck: entrypoint.sh startet das Dashboard im
    # Hintergrund, ein gestorbener Prozess fiele sonst niemandem auf.
    db_path = (cfg.raw.get("state") or {}).get("db_path")
    HeartbeatThread(Path(db_path).parent if db_path else None, "web").start()
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
