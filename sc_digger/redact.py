"""Zugangsdaten aus Log-Ausgaben, Fehlermeldungen und der Health-DB heraushalten.

Der Telegram-Bot-Token steckt in jeder API-URL (https://api.telegram.org/bot<TOKEN>/...).
requests schreibt diese URL in HTTPError-Meldungen, und damit landete der Token im
Container-Log, in der Health-DB und im Health-Alarm. Der SoundCloud-Token steckt in der
scdl-Kommandozeile und damit in subprocess-Fehlern (z. B. TimeoutExpired).
"""
from __future__ import annotations

import logging
import os
import re
import traceback

_TG_TOKEN_RE = re.compile(r"bot\d{5,}:[A-Za-z0-9_-]{20,}")
_SECRET_ENV = (
    "TELEGRAM_BOT_TOKEN",
    "SOUNDCLOUD_AUTH_TOKEN",
    "SC_DIGGER_WEB_PASSWORD",
    "SC_DIGGER_WAKE_URL",
)
# Token: mindestens 8 Zeichen aus [A-Za-z0-9._-] UND mindestens eine Ziffer.
# Die Ziffer verhindert Fehltreffer bei normalen Wörtern ("OAuth required").
_TOKEN_BODY = r"(?=[A-Za-z0-9._-]*\d)[A-Za-z0-9._-]{8,}"
_OAUTH_HEADER_RE = re.compile(r"(OAuth\s+)" + _TOKEN_BODY + r"(?=[\s&]|$)", re.IGNORECASE)
_OAUTH_URL_PARAM_RE = re.compile(r"(oauth_token=)" + _TOKEN_BODY + r"(?=[\s&]|$)", re.IGNORECASE)
_AUTH_TOKEN_ARG_RE = re.compile(r"(--auth-token[=\s])" + _TOKEN_BODY + r"(?=[\s&]|$)", re.IGNORECASE)


def redact(text: object) -> str:
    """Ersetzt bekannte Zugangsdaten in einem beliebigen Text durch ***."""
    s = str(text)
    s = _TG_TOKEN_RE.sub("bot***", s)
    
    # Entferne OAuth-Tokens aus verschiedenen Stellen
    s = _OAUTH_HEADER_RE.sub(r"\1***", s)
    s = _OAUTH_URL_PARAM_RE.sub(r"\1***", s)
    s = _AUTH_TOKEN_ARG_RE.sub(r"\1***", s)
    
    for name in _SECRET_ENV:
        value = os.environ.get(name)
        if value and len(value) >= 8:
            s = s.replace(value, "***")
    return s


class RedactingFormatter(logging.Formatter):
    """Formatter, der die komplette Ausgabe inkl. Traceback bereinigt."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class RedactingFilter(logging.Filter):
    """Filter, der auch bei fremden Handlern (z. B. Uvicorn) Nachricht und Argumente bereinigt."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            # record.args bleibt erhalten: Uvicorns AccessFormatter entpackt das Tupel in fünf
            # Felder (client_addr, method, full_path, http_version, status_code). Ein Filter, der
            # args auf None setzt, lässt dort pro Zugriffszeile einen "--- Logging error ---" werfen.
            # Deshalb einzeln maskieren und Länge, Reihenfolge und Typen unverändert lassen.
            args = record.args
            if isinstance(args, tuple):
                args = tuple(redact(a) if isinstance(a, str) else a for a in args)
            elif isinstance(args, dict):
                args = {key: redact(value) if isinstance(value, str) else value
                        for key, value in args.items()}
            # Die Format-Zeichenkette selbst kann ebenfalls einen Geheimwert tragen.
            msg = redact(record.msg)
            # Tracebacks entstehen erst beim Formatieren; uvicorn.error hängt einen eigenen
            # Formatter an, der den Root-Formatter nicht nutzt. Deshalb den Text vorab maskieren
            # und zwischenspeichern — logging.Formatter nutzt record.exc_text, wenn es gesetzt ist.
            if record.exc_info and not record.exc_text:
                exc_text = redact("".join(traceback.format_exception(*record.exc_info)))
            else:
                exc_text = record.exc_text
            stack_info = redact(record.stack_info) if record.stack_info else record.stack_info
        except Exception:
            # Fail-closed: im Fehlerfall lieber komplett maskieren als unmaskierte Daten loggen.
            record.msg = "***"
            record.args = None
            return True
        record.msg = msg
        record.args = args
        record.exc_text = exc_text
        record.stack_info = stack_info
        return True


def install_redacting_logging(level: int) -> None:
    """logging.basicConfig-Ersatz: jede Log-Zeile läuft durch redact()."""
    logging.basicConfig(level=level)
    root = logging.getLogger()
    root.setLevel(level)
    fmt = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    redacting_filter = RedactingFilter()
    for handler in root.handlers:
        handler.setFormatter(fmt)
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(redacting_filter)
    if not any(isinstance(f, RedactingFilter) for f in root.filters):
        root.addFilter(redacting_filter)
