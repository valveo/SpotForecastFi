"""Logging setup that never writes API credentials.

The ENTSO-E token and the Open-Meteo key travel as URL query parameters, and
HTTP libraries can log request URLs (httpx at INFO) or put them in exception
text. Every log line goes through a formatter that masks such parameters.
"""

from __future__ import annotations

import logging
import os
import re

# Query parameters and headers that carry credentials.
_SECRET = re.compile(r"(?i)\b(securityToken|apikey|api_key|x-api-key|token)=([^&\s'\"]+)")
_BEARER = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]+")


def redact(text: str) -> str:
    text = _SECRET.sub(lambda m: f"{m.group(1)}=***", text)
    return _BEARER.sub(lambda m: f"{m.group(1)} ***", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging() -> None:
    logging.basicConfig(
        level=(os.environ.get("LOG_LEVEL", "").strip() or "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    formatter = RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
    # httpx logs full request URLs at INFO; keep it quiet as well.
    logging.getLogger("httpx").setLevel(logging.WARNING)
