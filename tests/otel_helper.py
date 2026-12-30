"""Run one telemetry scenario in a fresh Python process (called by tests/test_telemetry.py)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from gulliver import core
from gulliver.config import load_settings


def _toml_string(value: str) -> str:
    return json.dumps(value)


def _settings(root: Path, enabled: bool = True):
    config = root / ("enabled.toml" if enabled else "disabled.toml")
    state = root / ("state-enabled" if enabled else "state-disabled")
    config.write_text(
        'default_connection = "local"\n'
        f"state_dir = {_toml_string(str(state))}\n"
        "[connections.local]\n"
        'engine = "duckdb"\n'
        'path = ":memory:"\n'
        "[telemetry]\n"
        f"enabled = {'true' if enabled else 'false'}\n",
        encoding="utf-8",
    )
    return load_settings(config_path=config)


def memory(root: Path, failure: bool) -> None:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    secret = "sk-" + "test" + "-not-real-" + "1234567890"
    sql = f"select cast('{secret}' as integer)" if failure else f"select '{secret}' as value"
    result = core.run(_settings(root), sql)
    spans = [
        {
            "name": span.name,
            "attributes": dict(span.attributes),
            "status": span.status.status_code.name,
            "start_time": span.start_time,
            "end_time": span.end_time,
        }
        for span in exporter.get_finished_spans()
    ]
    print(json.dumps({
        "provider_same": trace.get_tracer_provider() is provider,
        "result_status": result["status"],
        "created_at": result.get("created_at"),
        "spans": spans,
    }))


def emit(root: Path, failure: bool = False) -> None:
    secret = "sk-" + "test" + "-not-real-" + "1234567890"
    sql = f"select cast('{secret}' as integer)" if failure else f"select '{secret}' as value"
    result = core.run(_settings(root), sql)
    print(json.dumps({"result_status": result["status"]}))


def export_noise(root: Path) -> None:
    """Direct exporter output for two failed batches, before Gulliver's repeated-message filter."""
    import io
    import logging
    import os

    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    stream = io.StringIO()
    logger = logging.getLogger("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    handler = logging.StreamHandler(stream)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    counts = []
    try:
        exporter = OTLPSpanExporter(endpoint=endpoint, timeout=0.2)
        results = []
        for _ in range(2):
            try:
                results.append(exporter.export([]).name)
            except Exception as exc:
                results.append(type(exc).__name__)   # exporter 1.36 raises a refused connection; 1.46 returns FAILURE
            counts.append(len([line for line in stream.getvalue().splitlines() if line]))
        exporter.shutdown()
    finally:
        logger.removeHandler(handler)
    lines = [line for line in stream.getvalue().splitlines() if line]
    print(json.dumps({"results": results, "counts": counts, "lines": lines}))


def hang(root: Path) -> None:
    start = time.perf_counter()
    plain = core.run(_settings(root, enabled=False), "select 1 as value")
    plain_elapsed = time.perf_counter() - start

    from gulliver import telemetry

    original_runtime = telemetry._otlp_runtime
    setup_elapsed: list[float] = []

    def timed_runtime():
        begin = time.perf_counter()
        try:
            return original_runtime()
        finally:
            setup_elapsed.append(time.perf_counter() - begin)

    telemetry._otlp_runtime = timed_runtime
    try:
        first = core.run(_settings(root), "select 2 as value")
    finally:
        telemetry._otlp_runtime = original_runtime
    start = time.perf_counter()
    traced = core.run(_settings(root), "select 3 as value")
    traced_elapsed = time.perf_counter() - start
    print(json.dumps({
        "plain_status": plain["status"],
        "first_status": first["status"],
        "traced_status": traced["status"],
        "plain_elapsed": plain_elapsed,
        "setup_elapsed": sum(setup_elapsed),
        "traced_elapsed": traced_elapsed,
    }))


def main() -> None:
    scenario = sys.argv[1]
    root = Path(sys.argv[2])
    root.mkdir(parents=True, exist_ok=True)
    if scenario == "memory-success":
        memory(root, failure=False)
    elif scenario == "memory-failure":
        memory(root, failure=True)
    elif scenario == "emit":
        emit(root)
    elif scenario == "emit-failure":
        emit(root, failure=True)
    elif scenario == "export-noise":
        export_noise(root)
    elif scenario == "hang":
        hang(root)
    else:
        raise SystemExit(f"unknown scenario {scenario}")


if __name__ == "__main__":
    main()
