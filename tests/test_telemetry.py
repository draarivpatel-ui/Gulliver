from __future__ import annotations

import asyncio
import calendar
import importlib.util
import json
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from gulliver.config import ConfigError, load_settings
from gulliver.store import parse_iso
from gulliver.telemetry import span_attributes

OTEL_PACKAGES = (
    "opentelemetry.sdk.trace",
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.proto.collector.trace.v1.trace_service_pb2",
)
ALLOWED_ATTRIBUTES = {
    "db.system.name",
    "db.namespace",
    "db.operation.name",
    "db.response.returned_rows",
    "db.query.text",
    "error.type",
    "gulliver.action",
    "gulliver.status",
    "gulliver.connection",
    "gulliver.receipt.id",
    "gulliver.agent",
    "gulliver.estimate.bytes",
    "gulliver.estimate.cost_usd",
    "gulliver.actual.bytes",
    "gulliver.actual.cost_usd",
    "gulliver.lint.rules",
}


def _has_otel() -> bool:
    try:
        return all(importlib.util.find_spec(package) is not None for package in OTEL_PACKAGES)
    except ModuleNotFoundError:
        return False


@contextmanager
def _hanging_endpoint():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def hang():
        try:
            conn, _ = listener.accept()
            conn.settimeout(5)
            try:
                conn.recv(4096)
                time.sleep(5)
            finally:
                conn.close()
        except OSError:
            pass

    thread = threading.Thread(target=hang, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        listener.close()
        thread.join(timeout=6)


def _helper(tmp_path: Path, scenario: str, extra_env: dict[str, str] | None = None,
            timeout: int = 30) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GULLIVER_AGENT": "otel-test", **(extra_env or {})}
    return subprocess.run(
        [sys.executable, str(Path(__file__).with_name("otel_helper.py")), scenario, str(tmp_path)],
        capture_output=True, text=True, check=False, timeout=timeout, env=env,
    )


def _settings(tmp_path: Path, sql_text: bool = False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "gulliver.toml"
    password = "not-a-real-" + "pass"
    pg_dsn = "postgresql" + f"://user:{password}@example/app"
    config.write_text(
        'default_connection = "local"\n'
        "[connections.local]\n"
        'engine = "duckdb"\n'
        'path = ":memory:"\n'
        "[connections.pg]\n"
        f'dsn = "{pg_dsn}"\n'
        "[telemetry]\n"
        "enabled = true\n"
        f"sql_text = {'true' if sql_text else 'false'}\n"
    )
    return load_settings(config_path=config)


def test_telemetry_config(tmp_path):
    settings = _settings(tmp_path, sql_text=True)
    assert settings.telemetry.enabled is True
    assert settings.telemetry.sql_text is True
    assert _settings(tmp_path / "other").telemetry.sql_text is False


def test_telemetry_config_refuses_unknown_and_nonboolean(tmp_path):
    config = tmp_path / "gulliver.toml"
    config.write_text("[telemetry]\nendpoint = true\n")
    with pytest.raises(ConfigError, match="Unknown telemetry keys: endpoint"):
        load_settings(config_path=config)
    config.write_text("[telemetry]\nenabled = 1\n")
    with pytest.raises(ConfigError, match="enabled=1 must be true or false"):
        load_settings(config_path=config)


def test_attributes_are_fixed_and_actual_cost_comes_from_the_receipt(tmp_path, monkeypatch):
    secret = "sk-" + "test" + "-not-real-" + "1234567890"
    monkeypatch.setenv("GULLIVER_AGENT", "identity-agent")
    settings = _settings(tmp_path)
    receipt = {
        "receipt_id": "gv-test-run",
        "created_at": "2026-12-29T12:00:01+00:00",
        "action": "run",
        "status": "ok",
        "connection": "local",
        "engine": "duckdb",
        "sql": f"select '{secret}' as value",
        "sql_hash": "abc123",
        "statement": {"kind": "read"},
        "estimate": {"bytes": 1000, "cost_usd": 0.2},
        "actual": {"rows": 1, "bytes": 250, "cost_usd": 0.75, "runtime_s": 1.0},
        "error": f"database quoted {secret}",
        "preview": [{"value": secret}],
        "parameters": [secret],
        "dsn": "postgresql" + f"://u:{secret}@example/db",
        "lint": [{"rule": "GV001"}, {"rule": "GV020"}],
    }
    attrs = span_attributes(receipt, settings)
    assert set(attrs) <= ALLOWED_ATTRIBUTES
    assert attrs["gulliver.actual.cost_usd"] == 0.75
    assert attrs["gulliver.actual.bytes"] == 250
    assert attrs["gulliver.agent"] == "identity-agent"
    assert attrs["db.response.returned_rows"] == 1
    assert attrs["gulliver.lint.rules"] == ["GV001", "GV020"]
    assert "db.query.text" not in attrs
    assert secret not in json.dumps(attrs)
    assert receipt["sql_hash"] not in json.dumps(attrs)   # a hash of the SQL can confirm a guess about its values
    assert not any(key in attrs for key in ("error", "preview", "parameters", "dsn"))

    pg_attrs = span_attributes({**receipt, "connection": "pg", "engine": "postgres"}, settings)
    assert pg_attrs["db.system.name"] == "postgresql"
    assert pg_attrs["db.namespace"] == "app"
    assert "not-a-real-" + "pass" not in json.dumps(pg_attrs)


@pytest.mark.parametrize("sql, expected", [
    ("insert into t select 1", "INSERT"),
    ("create table out_table as select 1", "CREATE"),
    ("-- nightly load\ninsert into t select 1", None),
    ("with x as (select 1) insert into t select * from x", None),
])
def test_a_write_is_never_named_select(tmp_path, sql, expected):
    from gulliver.sqlsafety import classify

    statement = classify(sql).public()
    assert statement["kind"] == "write"
    receipt = {"engine": "duckdb", "sql": sql, "statement": statement}
    assert span_attributes(receipt, _settings(tmp_path)).get("db.operation.name") == expected


def test_sql_text_is_opt_in(tmp_path):
    sql = "select 'not a secret' as value"
    receipt = {"action": "run", "status": "ok", "connection": "local", "engine": "duckdb", "sql": sql,
               "statement": {"kind": "read"}}
    assert "db.query.text" not in span_attributes(receipt, _settings(tmp_path / "off"))
    assert span_attributes(receipt, _settings(tmp_path / "on", sql_text=True))["db.query.text"] == sql


def test_otlp_timeout_variables_are_left_to_the_exporter(monkeypatch):
    from gulliver.telemetry import _exporter_options

    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TIMEOUT", raising=False)
    assert _exporter_options() == {"timeout": 2.0}
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "10")
    assert _exporter_options() == {}
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "10")
    assert _exporter_options() == {}
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "")
    assert _exporter_options() == {}


class _Spans:
    """Stands in for the tracer and its spans, and counts them by receipt id."""

    def __init__(self, failure=None):
        self.ids, self.failure = [], failure

    def start_span(self, name, attributes, **more):
        self.ids.append(attributes["gulliver.receipt.id"])
        if self.failure:
            raise self.failure
        return self

    def end(self, end_time):
        pass


def _state_size(telemetry):
    return sum(len(value) for value in vars(telemetry).values() if isinstance(value, (set, dict, list)))


@pytest.mark.parametrize("failure", [None, RuntimeError("export is broken")])
def test_a_long_running_server_keeps_no_receipt_ids(tmp_path, monkeypatch, failure):
    import gulliver.telemetry as telemetry
    from gulliver.store import Store

    config = tmp_path / "gulliver.toml"
    config.write_text(f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n[telemetry]\nenabled = true\n")
    settings = load_settings(config)
    spans = _Spans(failure)
    trace = SimpleNamespace(SpanKind=SimpleNamespace(CLIENT=1))
    monkeypatch.setattr(telemetry, "_runtime", {"tracer": spans, "trace": trace})
    before = _state_size(telemetry)
    saved = []
    for number in range(500):
        receipt = {"action": "run", "status": "ok", "number": number}
        saved.append(Store(settings.state_dir, settings).save_receipt(receipt))
        receipt["note"] = "saved again"   # a new Store, as every call of a tool makes one
        assert Store(settings.state_dir, settings).save_receipt(receipt) == saved[-1]
    assert spans.ids == saved   # one span for each receipt, also when the export fails
    assert _state_size(telemetry) == before
    last = Store(settings.state_dir, settings).load_receipt(saved[-1])
    assert (last["number"], last["note"]) == (499, "saved again")


def test_repeated_exporter_log_lines_are_suppressed_only_when_identical():
    from gulliver.telemetry import _OncePerMessageFilter

    filt = _OncePerMessageFilter()

    def record(text, *args):
        return logging.LogRecord("otel", logging.ERROR, __file__, 1, text, args, None)

    assert filt.filter(record("same failure")) is True
    assert filt.filter(record("same failure")) is False
    assert filt.filter(record("retrying in %.2fs", 0.9)) is True
    assert filt.filter(record("retrying in %.2fs", 1.1)) is False   # retry jitter is still the same repeated warning
    assert filt.filter(record("different failure")) is True
    for number in range(10_000):
        assert filt.filter(record(f"failure {number}")) is True
        assert filt.filter(record(f"failure {number}")) is False
        assert len(filt.seen) <= filt.MAX_SEEN


def test_owned_provider_shutdown_removes_the_exporter_filter(monkeypatch):
    import gulliver.telemetry as telemetry

    class Provider:
        stopped = False

        def shutdown(self):
            self.stopped = True

    provider = Provider()
    logger = logging.getLogger("otel-filter-lifecycle-test")
    noise_filter = telemetry._OncePerMessageFilter()
    logger.addFilter(noise_filter)
    monkeypatch.setattr(telemetry, "_runtime", {
        "owns_provider": True,
        "provider": provider,
        "exporter_logger": logger,
        "exporter_filter": noise_filter,
    })
    telemetry._shutdown()
    assert provider.stopped is True
    assert noise_filter not in logger.filters


def test_receipt_time_is_end_minus_runtime():
    from gulliver.telemetry import _times

    start, end = _times({"created_at": "2026-12-29T12:00:10+00:00", "actual": {"runtime_s": 2.5}})
    assert end - start == 2_500_000_000
    zero_start, zero_end = _times({"created_at": "2026-12-29T12:00:10+00:00"})
    assert zero_start == zero_end


@pytest.mark.skipif(os.environ.get("GULLIVER_TEST_NO_OTEL") != "1", reason="runs in the plain-install CI job")
def test_the_plain_install_cannot_import_the_otel_sdk_or_exporter():
    code = "import opentelemetry.sdk.trace; import opentelemetry.exporter.otlp.proto.http.trace_exporter"
    probe = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False, timeout=10)
    assert probe.returncode != 0
    assert "No module named" in probe.stderr


@pytest.mark.skipif(_has_otel(), reason="OpenTelemetry is installed in this environment")
def test_gulliver_runs_when_the_otel_extra_is_missing(tmp_path):
    config = tmp_path / "gulliver.toml"
    config.write_text(
        'default_connection = "local"\n'
        f"state_dir = {json.dumps(str(tmp_path / 'state'))}\n"
        "[connections.local]\n"
        'engine = "duckdb"\n'
        'path = ":memory:"\n'
        "[telemetry]\n"
        "enabled = true\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "gulliver.cli", "--config", str(config), "--json", "preflight", "SELECT 1"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "ok"
    assert "otel extra is not installed" in result.stderr


@pytest.mark.skipif(not _has_otel(), reason="needs the otel extra")
@pytest.mark.parametrize("failure", [False, True])
def test_existing_provider_is_used_and_no_secret_reaches_a_span(tmp_path, failure):
    result = _helper(tmp_path, "memory-failure" if failure else "memory-success")
    assert result.returncode == 0, result.stderr + result.stdout
    payload = json.loads(result.stdout)
    assert payload["provider_same"] is True
    assert len(payload["spans"]) == 1
    span = payload["spans"][0]
    created = parse_iso(payload["created_at"])
    expected_end = calendar.timegm(created.utctimetuple()) * 1_000_000_000 + created.microsecond * 1000
    assert span["end_time"] == expected_end
    assert 0 <= span["end_time"] - span["start_time"] < 10_000_000_000
    assert span["name"] == "gulliver run SELECT"
    if failure:
        assert payload["result_status"] == "error"
        assert span["status"] == "ERROR"
    else:
        assert payload["result_status"] == "ok"
        assert span["status"] == "UNSET"


class _OTLPHandler(BaseHTTPRequestHandler):
    received: queue.Queue[tuple[str, bytes]] | None = None

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.received.put((self.path, body))
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


def _attrs(items) -> dict[str, object]:
    def value(of):
        kind = of.WhichOneof("value")
        if kind is None:
            return None
        if kind == "array_value":
            return [value(item) for item in of.array_value.values]
        return getattr(of, kind)

    return {item.key: value(item.value) for item in items}


def _span_attrs(span) -> dict[str, object]:
    return _attrs(span.attributes)


@pytest.mark.skipif(not _has_otel(), reason="needs the otel extra")
@pytest.mark.parametrize("failure", [False, True])
def test_real_otlp_http_receiver_gets_a_span_without_the_secret(tmp_path, failure):
    received: queue.Queue[tuple[str, bytes]] = queue.Queue()
    _OTLPHandler.received = received
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OTLPHandler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    port = server.server_address[1]
    env = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
        "OTEL_EXPORTER_OTLP_COMPRESSION": "none",
        "OTEL_BSP_SCHEDULE_DELAY": "100",
    }
    try:
        result = _helper(tmp_path, "emit-failure" if failure else "emit", env, timeout=20)
        assert result.returncode == 0, result.stderr + result.stdout
        path, body = received.get(timeout=10)
    finally:
        server.server_close()
        thread.join(timeout=2)
    assert path == "/v1/traces"
    secret = "sk-" + "test" + "-not-real-" + "1234567890"
    assert secret.encode() not in body

    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    request = ExportTraceServiceRequest()
    request.ParseFromString(body)
    span = request.resource_spans[0].scope_spans[0].spans[0]
    attrs = _span_attrs(span)
    resource_attrs = _attrs(request.resource_spans[0].resource.attributes)
    assert resource_attrs["service.name"] == "gulliver"
    assert request.resource_spans[0].schema_url == "https://opentelemetry.io/schemas/1.46.0"
    kind_name = span.DESCRIPTOR.fields_by_name["kind"].enum_type.values_by_number[span.kind].name
    assert kind_name == "SPAN_KIND_CLIENT"
    assert span.name == "gulliver run SELECT"
    assert attrs["db.system.name"] == "duckdb"
    assert attrs["gulliver.agent"] == "otel-test"
    assert "db.query.text" not in attrs
    if failure:
        assert attrs["error.type"] == "engine_error"
    else:
        assert attrs["db.response.returned_rows"] == 1


@pytest.mark.skipif(not _has_otel(), reason="needs the otel extra")
def test_failed_export_noise_and_exporter_version_behavior(tmp_path):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}"}
    result = _helper(tmp_path, "export-noise", env, timeout=15)
    assert result.returncode == 0, result.stderr + result.stdout
    payload = json.loads(result.stdout)
    assert len(payload["results"]) == 2
    if payload["results"] == ["FAILURE", "FAILURE"]:   # exporter 1.46; 1.36 raises refused connections instead
        assert payload["counts"][0] > 0
        assert payload["counts"][1] > payload["counts"][0]
    else:
        assert all("Error" in item for item in payload["results"])


@pytest.mark.skipif(not _has_otel(), reason="needs the otel extra")
def test_a_hanging_collector_does_not_wait_in_the_query(tmp_path):
    with _hanging_endpoint() as endpoint:
        result = _helper(tmp_path, "hang", {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint}, timeout=15)
    assert result.returncode == 0, result.stderr + result.stdout
    payload = json.loads(result.stdout)
    assert payload["plain_status"] == "ok"
    assert payload["first_status"] == "ok"
    assert payload["traced_status"] == "ok"
    print(f"otel-first-setup={payload['setup_elapsed']:.3f}s plain-query={payload['plain_elapsed']:.3f}s "
          f"traced-query={payload['traced_elapsed']:.3f}s")
    assert payload["traced_elapsed"] < max(1.5, payload["plain_elapsed"] + 1.0)


def _write_cli_config(root: Path, enabled: bool) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    config = root / ("on.toml" if enabled else "off.toml")
    config.write_text(
        'default_connection = "local"\n'
        f"state_dir = {json.dumps(str(root / ('state-on' if enabled else 'state-off')))}\n"
        "[connections.local]\n"
        'engine = "duckdb"\n'
        'path = ":memory:"\n'
        "[telemetry]\n"
        f"enabled = {'true' if enabled else 'false'}\n"
    )
    return config


def _timed_cli(config: Path, endpoint: str) -> tuple[float, subprocess.CompletedProcess[str]]:
    env = {**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": endpoint}
    start = time.perf_counter()
    result = subprocess.run(
        [sys.executable, "-m", "gulliver.cli", "--config", str(config), "--json", "run", "select 1 as value"],
        capture_output=True, text=True, check=False, timeout=15, env=env,
    )
    return time.perf_counter() - start, result


@pytest.mark.skipif(not _has_otel(), reason="needs the otel extra")
@pytest.mark.parametrize("collector", ["refused", "hang"])
def test_cli_exit_with_a_down_collector_stays_close_to_telemetry_off(tmp_path, collector):
    if collector == "refused":
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        endpoint_context = nullcontext(f"http://127.0.0.1:{port}")
    else:
        endpoint_context = _hanging_endpoint()
    with endpoint_context as endpoint:
        plain, plain_result = _timed_cli(_write_cli_config(tmp_path / "plain", False), endpoint)
        traced, traced_result = _timed_cli(_write_cli_config(tmp_path / "traced", True), endpoint)
    assert plain_result.returncode == 0, plain_result.stderr
    assert traced_result.returncode == 0, traced_result.stderr
    assert json.loads(plain_result.stdout)["status"] == "ok"
    assert json.loads(traced_result.stdout)["status"] == "ok"
    print(f"cli-exit collector={collector} plain={plain:.3f}s traced={traced:.3f}s extra={traced - plain:.3f}s")
    assert traced - plain < 4.0   # generous runner slack; exact proof numbers are in the report


@pytest.mark.skipif(not _has_otel(), reason="needs the otel extra")
def test_stdio_mcp_stdout_stays_protocol_clean_with_telemetry_on(tmp_path):
    pytest.importorskip("mcp.server.mcpserver.resolve")
    from mcp import Client, StdioServerParameters

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    config = _write_cli_config(tmp_path, True)
    src = str(Path(__file__).resolve().parent.parent / "src")
    env = {
        **os.environ,
        "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", ""),
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
        "OTEL_BSP_SCHEDULE_DELAY": "50",
        "GULLIVER_AGENT": "stdio-otel-test",
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "gulliver.mcp_server", "--config", str(config), "--toolset", "core"],
        env=env,
    )

    async def go():
        async with Client(params) as client:
            result = await client.call_tool("gulliver_run", {"sql": "select 1 as value"})
            await asyncio.sleep(0.5)
            return result.structured_content

    # A non-JSON telemetry or logging line on stdout would break the MCP client's stdio reader.
    assert asyncio.run(go())["status"] == "ok"
