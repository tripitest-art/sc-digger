import logging

from sc_digger.redact import RedactingFilter
from sc_digger.web.__main__ import attach_redaction_to_uvicorn_loggers

GEHEIM = "supergeheim1234"


def test_filter_masks_string_args_und_haelt_struktur(monkeypatch):
    monkeypatch.setenv("SC_DIGGER_WEB_PASSWORD", GEHEIM)
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1234", "GET", f"/?probe={GEHEIM}", "1.1", 401),
        None,
    )
    assert RedactingFilter().filter(record) is True
    assert record.args is not None
    assert len(record.args) == 5
    formatiert = record.msg % record.args
    assert GEHEIM not in formatiert
    assert "***" in formatiert
    assert formatiert.endswith("401")


def test_uvicorn_logger_tragen_den_filter():
    namen = attach_redaction_to_uvicorn_loggers()
    assert "uvicorn.access" in namen
    assert "uvicorn.error" in namen
    for name in namen:
        assert any(isinstance(f, RedactingFilter) for f in logging.getLogger(name).filters)
