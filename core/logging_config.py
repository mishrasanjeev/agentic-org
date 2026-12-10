"""Process-wide structured logging (bug sheet 2026-09-14 #8).

Before this module existed nothing called ``structlog.configure`` or
``logging.dictConfig``: structlog fell back to its development
``ConsoleRenderer`` (multi-line tracebacks) and stdlib loggers (uvicorn,
SQLAlchemy, Celery) each rendered their own format, so container log
collectors saw multi-line records with no request correlation.

``configure_logging()`` routes structlog through stdlib ``logging`` with a
``ProcessorFormatter`` so every record from either API renders through the
same chain: contextvars (``request_id`` bound by
``api.middleware.request_id`` / the Celery signals in
``core.tasks.celery_app``) + level + ISO timestamp + exception text, then a
single-line JSON object (or the console renderer for ``env=test``).

Call it once per process: ``api/main.py`` at import, and the Celery
``setup_logging`` signal (Celery hijacks the root logger otherwise).
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog

from core.config import normalize_env, settings

LOG_FORMATS = ("json", "console")
_CONSOLE_ENVS = frozenset({"test"})
_configured_format: str | None = None
_installed_handler: logging.Handler | None = None


def resolve_log_format() -> str:
    """Return the effective renderer: explicit setting wins, else env default."""
    explicit = "log_format" in settings.model_fields_set
    requested = str(settings.log_format or "").strip().lower()
    if not explicit and normalize_env(settings.env) in _CONSOLE_ENVS:
        return "console"
    return requested if requested in LOG_FORMATS else "json"


# Keys whose values represent secrets, credentials, or direct PII and must never
# be emitted raw to container logs. Non-secret metadata keys (e.g. token_count,
# api_key_prefix, key_id, secret_name) are intentionally excluded so operational
# diagnostics remain intact.
_SENSITIVE_LOG_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "client_secret",
        "api_secret",
        "webhook_secret",
        "signing_secret",
        "access_token",
        "refresh_token",
        "id_token",
        "bearer_token",
        "auth_token",
        "session_token",
        "api_key",
        "apikey",
        "authorization",
        "proxy_authorization",
        "cookie",
        "set_cookie",
        "private_key",
        "private_key_pem",
        "credential",
        "credentials",
        "email",
        "user_email",
        "recipient_email",
        "to_email",
        "from_email",
    }
)
_INLINE_AUTH_HEADER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_INLINE_SECRET_KV = re.compile(
    r"\b(access_token|refresh_token|api_key|apikey|client_secret|password|passwd|webhook_secret|signing_secret)"
    r"(\s*[:=]\s*)([^\s&,\"';}]+)",
    re.IGNORECASE,
)
_MAX_SCRUB_DEPTH = 5


def _scrub_string(value: str) -> str:
    masked = _INLINE_AUTH_HEADER.sub(r"\1 [redacted]", value)
    masked = _INLINE_SECRET_KV.sub(r"\1\2[redacted]", masked)
    masked = _WEBHOOK_PATH_TOKEN.sub(r"\1[redacted]", masked)
    masked = _CHANNEL_VERIFY_TOKEN.sub(r"\1[redacted]", masked)
    return masked


def _scrub_value(value: Any, *, depth: int = 0) -> Any:
    if isinstance(value, str):
        return _scrub_string(value)
    if depth >= _MAX_SCRUB_DEPTH:
        return value
    if isinstance(value, dict):
        return {
            k: "[redacted]"
            if isinstance(k, str) and k.lower() in _SENSITIVE_LOG_KEYS and v is not None
            else _scrub_value(v, depth=depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(item, depth=depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(item, depth=depth + 1) for item in value)
    return value


def scrub_sensitive_fields(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Structlog processor: mask secret/PII keys and inline bearer/query credentials."""
    for key in list(event_dict.keys()):
        val = event_dict[key]
        if isinstance(key, str) and key.lower() in _SENSITIVE_LOG_KEYS and val is not None:
            event_dict[key] = "[redacted]"
        else:
            event_dict[key] = _scrub_value(val, depth=0)
    return event_dict


def _shared_processors() -> list[structlog.typing.Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        scrub_sensitive_fields,
    ]


_CLOUD_SEVERITY = {
    "debug": "DEBUG",
    "info": "INFO",
    "warning": "WARNING",
    "warn": "WARNING",
    "error": "ERROR",
    "exception": "ERROR",
    "critical": "CRITICAL",
}


def add_cloud_severity(_logger: Any, _method: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """Mirror ``level`` into ``severity`` for Google Cloud Logging.

    Cloud Run parses single-line JSON stdout into ``jsonPayload`` but only
    classifies entries by a top-level ``severity`` field. Without it every
    ERROR lands as DEFAULT and severity-based filters/alerts never match.
    """
    level = str(event_dict.get("level", "")).lower()
    event_dict.setdefault("severity", _CLOUD_SEVERITY.get(level, "DEFAULT"))
    return event_dict


def build_formatter(log_format: str) -> logging.Formatter:
    """Build the stdlib formatter used for structlog and foreign records alike."""
    renderer: structlog.typing.Processor = (
        structlog.dev.ConsoleRenderer(colors=False)
        if log_format == "console"
        else structlog.processors.JSONRenderer(sort_keys=True)
    )
    cloud_processors: list[structlog.typing.Processor] = [add_cloud_severity]
    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=_shared_processors(),
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            # Exceptions become a single ``exception`` string field so a
            # traceback never spans multiple log records/lines.
            structlog.processors.format_exc_info,
            *(cloud_processors if log_format == "json" else []),
            renderer,
        ],
    )


# Per-tenant webhook URLs end in a path token derived from the deployment
# secret (core/email_webhooks.py, core/cases/provider_webhooks.py,
# api/v1/commerce_runtime.py shopify_webhook_path_token). uvicorn's
# access log writes the whole request line, so without this every delivery
# would copy a reusable routing credential into the logs.
_WEBHOOK_PATH_TOKEN = re.compile(
    r"(/api/v1/webhooks/(?:email/[^/?\s]+/[^/?\s]+|providers/[^/?\s]+/[^/?\s]+|shopify/[^/?\s]+)/)[^/?\s]+"
)
_CHANNEL_VERIFY_TOKEN = re.compile(r"((?:hub(?:\.|%2e)verify_token)=)[^&\s\"]*", re.IGNORECASE)


def redact_webhook_path_tokens(record: logging.LogRecord) -> bool:
    """Logging filter: replace webhook path tokens in a request line; never drops a record."""
    if isinstance(record.args, tuple) and record.args:
        record.args = tuple(
            _CHANNEL_VERIFY_TOKEN.sub(r"\1[redacted]", _WEBHOOK_PATH_TOKEN.sub(r"\1[redacted]", arg))
            if isinstance(arg, str)
            else arg
            for arg in record.args
        )
    elif isinstance(record.msg, str):
        record.msg = _CHANNEL_VERIFY_TOKEN.sub(r"\1[redacted]", _WEBHOOK_PATH_TOKEN.sub(r"\1[redacted]", record.msg))
    return True


def _resolve_level() -> int:
    level = logging.getLevelName(str(settings.log_level or "INFO").upper())
    return level if isinstance(level, int) else logging.INFO


def _configure_uvicorn_loggers() -> None:
    # Uvicorn or a test may replace its access logger after initial setup.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers = []
        uv_logger.propagate = True
    access_logger = logging.getLogger("uvicorn.access")
    if redact_webhook_path_tokens not in access_logger.filters:
        access_logger.addFilter(redact_webhook_path_tokens)


def configure_logging() -> str:
    """Configure structlog + stdlib logging once; returns the format in use."""
    global _configured_format, _installed_handler
    log_format = resolve_log_format()
    if _configured_format == log_format:
        _configure_uvicorn_loggers()
        return log_format

    structlog.configure(
        processors=[
            *_shared_processors(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        # Must stay False: ``structlog.testing.capture_logs`` swaps the
        # processor chain at runtime and cached loggers would ignore it.
        cache_logger_on_first_use=False,
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(build_formatter(log_format))
    root = logging.getLogger()
    # Only replace the handler this module installed: pytest's caplog and
    # report handlers also live on the root logger and must survive.
    if _installed_handler is not None:
        root.removeHandler(_installed_handler)
    root.addHandler(handler)
    root.setLevel(_resolve_level())
    _installed_handler = handler

    # uvicorn installs its own handlers with propagate=False before the app
    # module is imported; fold them into the shared root handler.
    _configure_uvicorn_loggers()

    _configured_format = log_format
    return log_format
