"""Redaction in den Uvicorn-Loggern (#819).

Der RedactingFilter hing bisher nur am Root-Logger. Uvicorn legt `uvicorn`, `uvicorn.error` und
`uvicorn.access` beim Serverstart mit `propagate=False` und eigenen Handlern an, deshalb liefen
Zugriffszeilen (inklusive Query-String) im Klartext am Filter vorbei.
"""
from __future__ import annotations

import io
import logging

import pytest

from sc_digger.redact import RedactingFilter
from sc_digger.web.__main__ import attach_redaction_to_uvicorn_loggers
from uvicorn.logging import AccessFormatter, DefaultFormatter

GEHEIM = "supergeheim1234"
# Zeile, wie Uvicorn sie schreibt: client, method, full_path, http_version, status_code.
ACCESS_ARGS = ("127.0.0.1:1234", "GET", f"/?probe={GEHEIM}", "1.1", 401)


def _access_record() -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ACCESS_ARGS, None,
    )


class _Unlesbar:
    """Objekt, dessen str() wirft — so wirft auch record.getMessage()."""

    def __str__(self) -> str:
        raise RuntimeError("kaputt")


@pytest.fixture
def saubere_uvicorn_logger():
    """Setzt Handler, Level, propagate und Filter der Uvicorn-Logger nach dem Test zurück."""
    namen = ("uvicorn", "uvicorn.error", "uvicorn.access")
    zustand = {
        name: (
            list(logging.getLogger(name).handlers),
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
            list(logging.getLogger(name).filters),
        )
        for name in namen
    }
    yield namen
    for name, (handlers, level, propagate, filters) in zustand.items():
        logger = logging.getLogger(name)
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        logger.filters = filters


def test_fail_closed_setzt_nachricht_und_argumente_auf_maske():
    """Wirft die Maskierung, wird alles maskiert statt unmaskiert geloggt."""
    record = logging.LogRecord("test", logging.INFO, __file__, 1, _Unlesbar(), None, None)
    with pytest.raises(RuntimeError):
        record.getMessage()

    assert RedactingFilter().filter(record) is True
    assert record.msg == "***"
    assert record.args is None


def test_nicht_string_argumente_bleiben_unveraendert(monkeypatch):
    monkeypatch.setenv("SC_DIGGER_WEB_PASSWORD", GEHEIM)
    record = logging.LogRecord(
        "test", logging.INFO, __file__, 1, "%s %d %s", (f"a{GEHEIM}", 401, None), None,
    )

    RedactingFilter().filter(record)

    assert record.args[0] == "a***"
    assert record.args[1] == 401 and isinstance(record.args[1], int)
    assert record.args[2] is None
    assert GEHEIM not in record.msg


def test_zweiter_aufruf_haengt_keinen_doppelten_filter_an(saubere_uvicorn_logger):
    namen = attach_redaction_to_uvicorn_loggers()
    anzahl = {n: sum(isinstance(f, RedactingFilter) for f in logging.getLogger(n).filters)
              for n in namen}
    assert all(wert == 1 for wert in anzahl.values())

    assert attach_redaction_to_uvicorn_loggers() == namen

    for name in namen:
        assert sum(isinstance(f, RedactingFilter) for f in logging.getLogger(name).filters) == 1


def test_access_formatter_formatiert_maskiert_und_ohne_logging_error(monkeypatch, saubere_uvicorn_logger):
    """Der eigentliche Fehlerfall: AccessFormatter entpackt record.args in fünf Felder."""
    monkeypatch.setenv("SC_DIGGER_WEB_PASSWORD", GEHEIM)
    puffer = io.StringIO()
    handler = logging.StreamHandler(puffer)
    handler.setFormatter(AccessFormatter())
    logger = logging.getLogger("uvicorn.access")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False

    alt_raise = logging.raiseExceptions
    logging.raiseExceptions = True
    attach_redaction_to_uvicorn_loggers()
    try:
        logger.info('%s - "%s %s HTTP/%s" %d', *ACCESS_ARGS)
    finally:
        logging.raiseExceptions = alt_raise

    ausgabe = puffer.getvalue()
    assert "--- Logging error ---" not in ausgabe
    assert GEHEIM not in ausgabe
    assert 'GET /?probe=*** HTTP/1.1" 401' in ausgabe


def test_traceback_von_uvicorn_error_ist_maskiert(monkeypatch, saubere_uvicorn_logger):
    """uvicorn.error schreibt bei unbehandelten Ausnahmen einen eigenen Traceback."""
    monkeypatch.setenv("SC_DIGGER_WEB_PASSWORD", GEHEIM)
    puffer = io.StringIO()
    handler = logging.StreamHandler(puffer)
    handler.setFormatter(DefaultFormatter())
    logger = logging.getLogger("uvicorn.error")
    logger.handlers = [handler]
    logger.setLevel(logging.ERROR)
    logger.propagate = False
    attach_redaction_to_uvicorn_loggers()

    try:
        raise RuntimeError(f"Start mit Passwort {GEHEIM} fehlgeschlagen")
    except RuntimeError:
        logger.exception("Anwendung abgebrochen")

    ausgabe = puffer.getvalue()
    assert "Anwendung abgebrochen" in ausgabe
    assert "Traceback" in ausgabe
    assert GEHEIM not in ausgabe
    assert "***" in ausgabe
