"""Optional OpenTelemetry export of receipts. No OpenTelemetry import happens before telemetry is enabled."""

from __future__ import annotations

import atexit
import calendar
import logging
import os
import threading
import warnings
from contextlib import suppress
from datetime import timezone
from typing import Any
from urllib.parse import unquote, urlparse

from . import __version__
from .store import now_utc, parse_iso

SEMCONV_SCHEMA_URL = "https://opentelemetry.io/schemas/1.46.0"   # database conventions read at v1.46.0
MAX_SQL_TEXT_CHARS = 4096
_TIMEOUT_KEYS = ("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "OTEL_EXPORTER_OTLP_TIMEOUT")
_DIRECT = {"gulliver.action": "action", "gulliver.status": "status", "gulliver.connection": "connection",
           "gulliver.receipt.id": "receipt_id", "gulliver.sql.fingerprint": "sql_hash"}
_ACTUAL = {"gulliver.actual.bytes": "bytes", "gulliver.actual.cost_usd": "cost_usd"}
_ESTIMATE = {"gulliver.estimate.bytes": "bytes", "gulliver.estimate.cost_usd": "cost_usd"}

_lock = threading.RLock()
_runtime: Any = None
_runtime_failed = _shutdown_registered = False
_warned, _emitted = set(), set()


def _claim(receipt_id: str) -> bool:
    """True once for a receipt id; a receipt saved twice gets one span."""
    with _lock:
        first = receipt_id not in _emitted
        _emitted.add(receipt_id)
        return first


class _OncePerMessageFilter(logging.Filter):
    """A dead collector may otherwise repeat the same exporter error for every batch."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: set[tuple[int, str]] = set()

    def filter(self, record: logging.LogRecord) -> bool:
        key = (record.levelno, record.msg)
        first = key not in self.seen
        self.seen.add(key)
        return first


def _warn_once(key: str, message: str) -> None:
    with _lock:
        if key in _warned:
            return
        _warned.add(key)
    warnings.warn(message, RuntimeWarning, stacklevel=3)


def _exporter_options() -> dict[str, float]:
    """A set standard timeout belongs to the exporter; only an unset one gets Gulliver's two seconds."""
    return {} if any(key in os.environ for key in _TIMEOUT_KEYS) else {"timeout": 2.0}


class _ContainedExporter:
    """The export worker is telemetry too: an exporter exception must not escape into the process."""

    def __init__(self, exporter: Any) -> None:
        self.exporter = exporter

    def export(self, spans: Any) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult
        try:
            return self.exporter.export(spans)
        except Exception as exc:
            _warn_once("export", f"OpenTelemetry export failed ({type(exc).__name__}); spans are dropped.")
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        self.exporter.shutdown()   # provider shutdown is inside _shutdown's guard


def _shutdown() -> None:
    global _runtime
    with _lock:
        runtime, _runtime = _runtime, None
    if runtime is not None and runtime["owns_provider"]:
        with suppress(Exception):
            runtime["provider"].shutdown()
        logger = runtime.get("exporter_logger")
        noise_filter = runtime.get("exporter_filter")
        if logger is not None and noise_filter is not None:
            logger.removeFilter(noise_filter)   # the shared exporter logger belongs to the application again


def _otlp_runtime() -> dict[str, Any] | None:
    """Set up tracing once. An application tracer provider is used as it is and never replaced."""
    global _runtime, _runtime_failed, _shutdown_registered
    with _lock:
        if _runtime is not None:
            return _runtime
        if _runtime_failed:
            return None
        try:
            from opentelemetry import trace
            provider = trace.get_tracer_provider()
            owns_provider = False
            noise_filter = exporter_logger = None
            if type(provider).__name__ == "ProxyTracerProvider":
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                from opentelemetry.sdk.resources import Resource
                from opentelemetry.sdk.trace import TracerProvider
                from opentelemetry.sdk.trace.export import BatchSpanProcessor
                resource = Resource.create({}, schema_url=SEMCONV_SCHEMA_URL)
                if str(resource.attributes.get("service.name", "")).startswith("unknown_service"):
                    resource = resource.merge(Resource({"service.name": "gulliver"}, schema_url=SEMCONV_SCHEMA_URL))
                made = TracerProvider(resource=resource)
                exporter = _ContainedExporter(OTLPSpanExporter(**_exporter_options()))
                made.add_span_processor(BatchSpanProcessor(exporter))
                trace.set_tracer_provider(made)
                provider = trace.get_tracer_provider()
                owns_provider = provider is made
                if owns_provider:
                    exporter_logger = logging.getLogger("opentelemetry.exporter.otlp.proto.http.trace_exporter")
                    noise_filter = _OncePerMessageFilter()
                    exporter_logger.addFilter(noise_filter)
                else:
                    with suppress(Exception):
                        made.shutdown()   # another thread installed its provider first
            _runtime = {"tracer": trace.get_tracer("gulliver", __version__, schema_url=SEMCONV_SCHEMA_URL),
                        "provider": provider, "owns_provider": owns_provider, "trace": trace,
                        "exporter_logger": exporter_logger, "exporter_filter": noise_filter}
            if owns_provider and not _shutdown_registered:
                atexit.register(_shutdown)
                _shutdown_registered = True
            return _runtime
        except ImportError:
            _runtime_failed = True
            _warn_once("missing", "OpenTelemetry is enabled, but the otel extra is not installed "
                                 "(pip install 'gulliver-mcp[otel]'). Telemetry is off; Gulliver continues normally.")
        except Exception as exc:
            _runtime_failed = True
            _warn_once("setup", f"OpenTelemetry could not be set up ({type(exc).__name__}). Telemetry is off; "
                                "Gulliver continues normally.")
        return None


def _namespace(connection: Any | None) -> str | None:
    if connection is None:
        return None
    params, engine = connection.params, connection.engine
    if engine == "postgres":
        dsn = str(params.get("dsn") or "")
        database = unquote(urlparse(dsn).path.strip("/").split("/")[0]) if dsn else str(params.get("database") or "")
        return database or None
    if engine == "clickhouse":
        return str(params["database"]) if params.get("database") else None
    keys = {"bigquery": ("project", "dataset"), "snowflake": ("database", "schema")}.get(engine)
    if keys:
        return "|".join(str(params[key]) for key in keys if params.get(key)) or None
    return None   # DuckDB and SQLite paths are file locations, not namespaces, and can be personal paths


def _operation(receipt: dict[str, Any]) -> str | None:
    kind = (receipt.get("statement") or {}).get("kind")
    if kind == "read":
        return "SELECT"
    first = str(receipt.get("sql") or "").lstrip()[:6].upper()
    return first if kind == "write" and first in ("CREATE", "INSERT") else None   # left out when it is not clear


def _times(receipt: dict[str, Any]) -> tuple[int, int]:
    try:
        end_dt = parse_iso(str(receipt.get("created_at")))
    except (TypeError, ValueError):
        end_dt = now_utc()
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    actual = receipt.get("actual") or {}
    runtime = actual.get("runtime_s") if isinstance(actual, dict) else None
    valid = isinstance(runtime, (int, float)) and not isinstance(runtime, bool)
    end = calendar.timegm(end_dt.utctimetuple()) * 1_000_000_000 + end_dt.microsecond * 1000
    return max(0, end - int((max(0.0, float(runtime)) if valid else 0.0) * 1_000_000_000)), end


def _numbers(source: Any, mapping: dict[str, str]) -> dict[str, int | float]:
    if not isinstance(source, dict):
        return {}
    out = {}
    for key, field in mapping.items():
        value = source.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = value
    return out


def span_attributes(receipt: dict[str, Any], settings: Any) -> dict[str, Any]:
    """The fixed attribute list. Rows, parameters, DSNs and error texts are never copied."""
    attrs: dict[str, Any] = {}
    for key, field in _DIRECT.items():
        value = receipt.get(field)
        if value not in (None, ""):
            attrs[key] = str(value)

    engine = str(receipt.get("engine") or "")
    if engine:
        attrs["db.system.name"] = {"postgres": "postgresql"}.get(engine, engine)

    operation = _operation(receipt)
    if operation:
        attrs["db.operation.name"] = operation

    connection = str(receipt.get("connection") or "")
    namespace = _namespace(settings.connections.get(connection) if connection else None)
    if namespace:
        attrs["db.namespace"] = namespace

    actual = receipt.get("actual") or {}
    if isinstance(actual, dict) and isinstance(actual.get("rows"), int):
        attrs["db.response.returned_rows"] = actual["rows"]
    for key, value in _numbers(actual, _ACTUAL).items():
        attrs[key] = value
    for key, value in _numbers(receipt.get("estimate"), _ESTIMATE).items():
        attrs[key] = value

    if receipt.get("status") == "error":
        attrs["error.type"] = "cancelled" if receipt.get("reason") == "cancelled" else "engine_error"

    from .identity import current

    agent = current().agent
    if agent:
        attrs["gulliver.agent"] = agent

    rules = sorted({str(item.get("rule")) for item in receipt.get("lint") or []
                    if isinstance(item, dict) and item.get("rule")})
    if rules:
        attrs["gulliver.lint.rules"] = rules

    if settings.telemetry.sql_text and receipt.get("sql"):
        attrs["db.query.text"] = str(receipt["sql"])[:MAX_SQL_TEXT_CHARS]
    return attrs


def emit_receipt(receipt: dict[str, Any], settings: Any) -> None:
    """Emit at most one span for a receipt. Synchronous failures stay contained by store.py."""
    telemetry = getattr(settings, "telemetry", None)
    if telemetry is None or not telemetry.enabled:
        return
    rid = str(receipt.get("receipt_id") or "")
    if not rid or not _claim(rid):
        return
    runtime = _otlp_runtime()
    if runtime is None:
        return
    attrs = span_attributes(receipt, settings)
    start, end = _times(receipt)
    name = " ".join(part for part in ("gulliver", str(receipt.get("action") or "receipt"),
                                      attrs.get("db.operation.name")) if part)
    span = runtime["tracer"].start_span(name, kind=runtime["trace"].SpanKind.CLIENT,
                                        attributes=attrs, start_time=start)
    if receipt.get("status") == "error":
        span.set_status(runtime["trace"].Status(runtime["trace"].StatusCode.ERROR))
    span.end(end_time=end)
