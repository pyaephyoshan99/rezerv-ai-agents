"""Shared structured JSON logging (BUILD_SPEC.md section 13).

Usage::

    configure_logging("INFO")
    log = get_logger(__name__, run_id="R-0142", stage="planning")
    log.info("plan produced", extra={"steps": 4})

Context (``run_id``, ``stage``, ``agent``, ``attempt``) is bound explicitly on the adapter rather than kept
in global state. Known secret formats are redacted from every message and field before output.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from typing import Any, TextIO

CONTEXT_KEYS = ("run_id", "stage", "agent", "attempt")

_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),  # Anthropic API keys
    re.compile(r"\brzg_[A-Za-z0-9_\-]{16,}"),  # LLM gateway run tokens
    # GitHub tokens, including the stateless installation format ghs_<app id>_<JWT> (since 2026-04)
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_.\-]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b\d/\d{6,}(?:/\d{6,})?:[0-9a-fA-F]{16,}"),  # Asana personal access tokens
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{8,}"),  # git's http.extraHeader for GitHub
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),  # JWTs (GitHub App)
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)
REDACTED = "[REDACTED]"

# Attributes every LogRecord has; anything else on the record came from `extra`.
_STANDARD_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", None, None).__dict__.keys() | {"message", "asctime", "taskName"}
)


def redact(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, Mapping):
        return {str(k): _redact_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_value(v) for v in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    return redact(str(value))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(_redact_value(payload), ensure_ascii=False)


class ContextAdapter(logging.LoggerAdapter[logging.Logger]):
    """Logger adapter that adds bound context to every record."""

    def process(self, msg: Any, kwargs: MutableMapping[str, Any]) -> tuple[Any, MutableMapping[str, Any]]:
        extra = dict(self.extra or {})
        extra.update(kwargs.get("extra") or {})
        kwargs["extra"] = extra
        return msg, kwargs

    def bind(self, **context: Any) -> ContextAdapter:
        merged = dict(self.extra or {})
        merged.update({k: v for k, v in context.items() if v is not None})
        return ContextAdapter(self.logger, merged)


def get_logger(name: str, **context: Any) -> ContextAdapter:
    return ContextAdapter(logging.getLogger(name), {k: v for k, v in context.items() if v is not None})


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> None:
    """Send all ``rezerv_agents`` logs to ``stream`` (stderr by default) as JSON lines."""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("rezerv_agents")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False
