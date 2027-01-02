"""Keep API keys and the bot token out of every log line.

Gemini requests carry the key in the URL (``?key=...``), so a traceback of a
failed call can contain it. The redaction sits in the log-record factory: it
covers all loggers and handlers, including those litellm creates later.
"""
from __future__ import annotations

import logging
import os
import re
import traceback

_SECRET_ENV = re.compile(r"(_API_KEY|_TOKEN|_SECRET|_PASSWORD)$")
_URL_KEY = re.compile(r"([?&](?:key|api_key|access_token)=)[^&\s'\"<>)]+", re.IGNORECASE)
_MIN_SECRET_LEN = 8  # don't blank out short placeholder values like "x"
_MASK = "***"


def redact(value: object) -> str:
    """``str(value)`` with known secrets and URL keys masked."""
    text = _URL_KEY.sub(rf"\1{_MASK}", str(value))
    for name, secret in os.environ.items():
        if _SECRET_ENV.search(name) and len(secret) >= _MIN_SECRET_LEN:
            text = text.replace(secret, _MASK)
    return text


def install() -> None:
    """Redact messages and tracebacks of all log records (idempotent)."""
    base = logging.getLogRecordFactory()
    if getattr(base, "_redacting", False):
        return

    def factory(*args, **kwargs):
        record = base(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:  # bad format args: let logging report it as usual
            return record
        clean = redact(message)
        if clean != message:
            record.msg, record.args = clean, None
        if record.exc_info and record.exc_info[0] is not None:
            # Formatter reuses exc_text when it is already set.
            record.exc_text = redact("".join(traceback.format_exception(*record.exc_info))).rstrip("\n")
        return record

    factory._redacting = True
    logging.setLogRecordFactory(factory)
