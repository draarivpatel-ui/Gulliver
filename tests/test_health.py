"""gulliver health without a server; tests/test_postgres_live.py runs the SQL for real."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from gulliver import health
from gulliver.engines.base import EngineError


def _run(rows):
    return lambda _sql: rows


@pytest.fixture
def fake(monkeypatch, settings):
    def use(**checks):
        monkeypatch.setattr(health, "CHECKS", {name: (lambda run, c=c: c() if callable(c) else c)
                                               for name, c in checks.items()})

        @contextmanager
        def engine(_settings, _connection):
            yield SimpleNamespace(name="pg"), SimpleNamespace(name="postgres")

        monkeypatch.setattr(health, "_engine", engine)
        return settings
    return use


def _finding(rule, severity, obj="t"):
    return health._f(rule, severity, obj, "m", "f")


def test_status_order_limit_and_one_finding_per_index(fake):
    s = fake(a=[_finding("GH002", "warn", "i"), _finding("GH013", "info")],
             b=[_finding("GH003", "warn", "i"), _finding("GH001", "error")])
    res = health.health(s, limit=2)
    assert res["status"] == "fail" and res["counts"] == {"error": 1, "warn": 1, "info": 1}
    assert [f["rule"] for f in res["findings"]] == ["GH001", "GH002"] and res["findings_omitted"] == 1


def test_a_check_that_cannot_run_is_not_silence(fake):
    def refuse():
        raise EngineError("permission denied")

    res = health.health(fake(a=refuse, b=[]))
    assert res["status"] == "ok" and res["not_checked"] == [{"check": "a", "reason": "permission denied"}]
    assert "not_checked" in res["next_step"] and "not checked: a" in health.render_text(res)


def test_wrong_input_and_other_engines(settings):
    assert "Unknown check" in health.health(settings, checks=["nope"])["error"]
    assert "between 1 and 200" in health.health(settings, limit=0)["error"]
    assert "duckdb" in health.health(settings)["error"]


@pytest.mark.parametrize("last,kind,severity", [(1_500_000_000, "integer", None), (1_700_000_000, "integer", "warn"),
                                                (2_000_000_000, "integer", "error"), (2_000_000_000, "bigint", None),
                                                (None, "integer", None)])
def test_sequence_limits(last, kind, severity):
    found = health._sequences(_run([("s", last, 2**63 - 1, "t", "id", kind)]))
    assert [f["severity"] for f in found] == ([severity] if severity else [])


def test_autovacuum_off_table_is_warn_and_server_is_error():
    def run(sql):
        return [("on",)] if "pg_settings" in sql else [("events",)]

    found = health._autovacuum_off(run)
    assert [(f["rule"], f["name"], f["severity"], f["object"]) for f in found] == [
        ("GH015", "autovacuum-off", "warn", "events")]
    assert "ALTER TABLE events RESET (autovacuum_enabled);" in found[0]["fix"]

    def run_off(sql):
        return [("off",)] if "pg_settings" in sql else []

    found = health._autovacuum_off(run_off)
    assert [(f["rule"], f["severity"], f["object"]) for f in found] == [("GH015", "error", "server")]
    assert health._autovacuum_off(lambda sql: [("on",)] if "pg_settings" in sql else []) == []


def test_blocked_sessions_reports_the_blocker():
    found = health._blocked_sessions(_run([(42, "idle in transaction", 120, 3)]))
    assert [(f["rule"], f["name"], f["severity"], f["object"]) for f in found] == [
        ("GH016", "blocked-sessions", "warn", "pid 42")]
    assert "120s" in found[0]["message"] and "3 other session(s)" in found[0]["message"]
    assert found[0]["fix"] == "SELECT pg_terminate_backend(42);"   # cancel does nothing for an idle session
    assert health._blocked_sessions(_run([(7, "active", 5, 1)]))[0]["fix"] == "SELECT pg_cancel_backend(7);"
    assert health._blocked_sessions(_run([])) == []


def test_connections():
    assert health._connections(_run([(50, 97, 1)])) == []
    assert health._connections(_run([(80, 97, 1)]))[0]["severity"] == "warn"
    assert health._connections(_run([(97, 97, 1)]))[0]["severity"] == "error"
