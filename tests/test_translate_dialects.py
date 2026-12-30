"""gulliver translate: more dialects and their warnings (#344)."""

from __future__ import annotations

import pytest

from gulliver import features
from gulliver.cli import main
from gulliver.mcp_server import export_tools

NEW = ("clickhouse", "sqlite", "mysql", "redshift", "databricks", "trino", "tsql")


@pytest.mark.parametrize("dialect", NEW)
def test_new_dialect_in_both_directions(dialect):
    to_new = features.translate(None, "select 1 as a", dialect, "duckdb")
    assert to_new["status"] == "ok" and to_new["sql"].strip()
    to_duck = features.translate(None, "select 1 as a", "duckdb", dialect)
    assert to_duck["status"] == "ok" and to_duck["sql"].strip()


def test_clickhouse_and_mysql_conversions():
    r = features.translate(None, "select date_trunc('month', ts) from events", "clickhouse", "postgres")
    assert "dateTrunc" in r["sql"]
    r2 = features.translate(None, "select date_trunc('day', ts) from events", "mysql", "postgres")
    assert "DATE_ADD" in r2["sql"] and any("DATE_TRUNC" in w for w in r2["warnings"])


def test_tsql_and_trino_and_databricks_and_redshift_conversions():
    assert "TOP 5" in features.translate(None, "select * from t limit 5", "tsql", "postgres")["sql"]
    assert "DATE_TRUNC" in features.translate(None, "select date_trunc(ts, day) from t", "trino", "bigquery")["sql"]
    assert "DATE_TRUNC" in features.translate(None, "select date_trunc('day', ts) from t", "databricks",
                                              "postgres")["sql"]
    r = features.translate(None, "select generate_series(1, 10)", "redshift", "postgres")
    assert "GENERATE_SERIES" in r["sql"] and any("no GENERATE_SERIES" in w for w in r["warnings"])


def test_sqlite_warnings():
    now = features.translate(None, "select now()", "sqlite", "postgres")
    assert any("CURRENT_TIMESTAMP" in w for w in now["warnings"])
    trunc = features.translate(None, "select date_trunc('day', ts) from t", "sqlite", "postgres")
    assert any("TIMESTAMP_TRUNC" in w for w in trunc["warnings"])


def test_tsql_limit_warning():
    r = features.translate(None, "select * from t limit 5", "tsql", "postgres")
    assert any("no LIMIT" in w for w in r["warnings"])


def test_check_skipped_for_dialect_without_engine(settings):
    r = features.translate(settings, "select 1", "mysql", "duckdb", connection="default")
    assert r["check"]["status"] == "skipped"
    assert "no engine" in r["check"]["reason"]


def test_cli_and_mcp_offer_the_same_dialects(state):
    assert main(["translate", "select 1", "--to", "clickhouse"]) == 0
    assert main(["translate", "select 1", "--from", "mysql", "--to", "sqlite"]) == 0
    tools = {t["name"]: t for t in export_tools("mcp")}
    props = tools["gulliver_translate"]["inputSchema"]["properties"]
    for dialect in NEW:
        assert dialect in props["to_dialect"]["enum"]
        assert dialect in props["from_dialect"]["enum"]
