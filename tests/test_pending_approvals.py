"""Tests for `gulliver approve --list` (human pending approval listing)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import duckdb
import pytest

from gulliver import core, features
from gulliver.cli import main
from gulliver.config import load_settings
from gulliver.engines.base import EXACT, Estimate
from gulliver.engines.duckdb_engine import DuckDBEngine
from gulliver.identity import Identity, use
from gulliver.store import APPROVAL_TTL, Store, iso, now_utc


def _snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _save_request(store, rid, *, gate_cost=0.50, agent="analyst", **fields):
    rec = {"receipt_id": rid, "action": "run", "status": "needs_approval", "connection": "default",
           "sql": "SELECT 1", "sql_hash": f"hash-{rid}", **fields}
    if gate_cost is not None:
        rec["gate"] = {"cost_for_gate_usd": gate_cost}
    if agent:
        rec["agent"] = agent
    store.save_receipt(rec)


def test_empty_state_human_and_json_and_no_writes(state, capsys):
    assert not state.exists()

    assert main(["approve", "--list"]) == 0
    out = capsys.readouterr().out
    assert "No pending approvals." in out
    assert "next:" in out
    assert not state.exists()

    assert main(["approve", "--list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"
    assert data["pending"] == []
    assert data["count"] == 0
    assert data["message"] == "No pending approvals."
    assert data["next_step"]
    assert not state.exists()


def test_single_pending_request_hides_previews_and_shows_next_step(state, capsys):
    store = Store(state)
    _save_request(
        store,
        "gv-20261230-100000-run-1111111111111111",
        sql="SELECT\n  user_id,\n  SUM(amount)\nFROM orders\nGROUP BY 1",
        gate_cost=1.25,
        agent="analyst-bot",
        preview=[{"email": "SECRET_PREVIEW_ROW@example.com"}],
        cached={"preview": [{"token": "SECRET_CACHED_ROW"}]},
    )

    assert main(["approve", "--list"]) == 0
    human = capsys.readouterr().out
    assert "gv-20261230-100000-run-1111111111111111" in human
    assert "analyst-bot" in human
    assert "$1.25" in human
    assert "SELECT user_id, SUM(amount) FROM orders GROUP BY 1" in human
    assert "next: gulliver approve gv-20261230-100000-run-1111111111111111" in human
    assert "SECRET_PREVIEW_ROW" not in human
    assert "SECRET_CACHED_ROW" not in human

    assert main(["approve", "--list", "--json"]) == 0
    raw = capsys.readouterr().out
    assert "SECRET_PREVIEW_ROW" not in raw
    assert "SECRET_CACHED_ROW" not in raw
    data = json.loads(raw)
    assert data["status"] == "ok"
    assert data["count"] == 1
    assert data["next_step"] == "gulliver approve gv-20261230-100000-run-1111111111111111"
    item = data["pending"][0]
    assert item["receipt_id"] == "gv-20261230-100000-run-1111111111111111"
    assert item["requester"] == "analyst-bot"
    assert item["estimated_cost_usd"] == pytest.approx(1.25)
    assert item["sql_preview"] == "SELECT user_id, SUM(amount) FROM orders GROUP BY 1"
    assert "preview" not in item
    assert "cached" not in item


def test_newest_first_ordering_and_short_single_line_sql(state, capsys):
    store = Store(state)
    now = now_utc()
    long_sql = "SELECT\n  " + ", ".join(f"col_{i}" for i in range(25)) + "\nFROM very_wide_events"

    # Save out of timestamp order.
    _save_request(store, "gv-mid", created_at=iso(now - timedelta(minutes=20)))
    _save_request(store, "gv-newest", sql=long_sql, created_at=iso(now - timedelta(minutes=5)))
    _save_request(store, "gv-oldest", created_at=iso(now - timedelta(hours=2)))

    assert main(["approve", "--list", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [p["receipt_id"] for p in data["pending"]] == ["gv-newest", "gv-mid", "gv-oldest"]
    assert data["next_step"] == "gulliver approve gv-newest"

    newest_sql = data["pending"][0]["sql_preview"]
    assert "\n" not in newest_sql
    assert "\r" not in newest_sql
    assert len(newest_sql) <= 80
    assert newest_sql.endswith("...")

    assert main(["approve", "--list"]) == 0
    human = capsys.readouterr().out
    assert human.index("gv-newest") < human.index("gv-mid") < human.index("gv-oldest")
    assert "next: gulliver approve gv-newest" in human


def test_filters_open_approved_expired_and_already_run(state):
    settings = load_settings()
    store = Store(state)
    now = now_utc()

    _save_request(store, "open", created_at=iso(now - timedelta(hours=1)))
    _save_request(store, "recent", created_at=iso(now - APPROVAL_TTL + timedelta(minutes=1)))
    _save_request(store, "expired", created_at=iso(now - APPROVAL_TTL))
    _save_request(store, "approved")
    store.approve("approved")

    earlier = iso(now - timedelta(minutes=10))
    _save_request(store, "ran", sql_hash="a", created_at=earlier)
    _save_request(store, "done", sql_hash="a", status="warn")
    _save_request(store, "ledger", sql_hash="b", created_at=earlier)
    store.record_spend({"kind": "run", "connection": "default", "sql_hash": "b", "cost_usd": 0.5})
    _save_request(store, "open-check", sql_hash="c", created_at=earlier)
    _save_request(store, "pre", sql_hash="c", action="preflight", status="ok")
    _save_request(store, "other", sql_hash="c", connection="other", status="ok")

    result = core.list_pending_approvals(settings)
    assert [p["receipt_id"] for p in result["pending"]] == ["open-check", "open", "recent"]


def test_same_second_run_before_and_after_uses_audit_order(state):
    settings = load_settings()
    store = Store(state)
    fields = {"created_at": iso(now_utc()), "sql_hash": "same"}
    _save_request(store, "before", status="ok", **fields)
    _save_request(store, "ask", agent=None, runaway={"agent": "loop-agent"}, reason="repeat", **fields)
    pending = core.list_pending_approvals(settings)["pending"]
    assert [p["requester"] for p in pending] == ["loop-agent"]
    _save_request(store, "after", status="ok", **fields)
    assert core.list_pending_approvals(settings)["pending"] == []


def test_cost_gate_captures_identity_and_supports_older_rows(tmp_path, state, monkeypatch):
    db_path = tmp_path / "tiny.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute("CREATE TABLE items AS SELECT i AS id FROM range(10) t(i)")
    con.close()

    class FixedCostDuckDB(DuckDBEngine):
        billed = True

        def estimate(self, sql):
            est = super().estimate(sql)
            return Estimate(bytes=est.bytes, rows=est.rows, cost_usd=0.45, accuracy=EXACT, source="fake")

        def cost_for(self, bytes_processed, runtime_s):
            return 0.45

    monkeypatch.setattr(core, "get_engine", lambda conn, read_only=True: FixedCostDuckDB(conn, read_only))
    settings = load_settings(
        dsn=str(db_path),
        budget_overrides={
            "max_query_usd": 1.0,
            "approval_over_usd": 0.25,
            "rehearse_over_usd": 10.0,
            "day_usd": 100.0,
            "velocity_usd": 0,
            "max_repeats": 0,
        },
    )

    with use(Identity("cost-agent")):
        run_res = core.run(settings, "SELECT COUNT(*) AS n FROM items")
    assert run_res["status"] == "needs_approval"
    assert run_res["agent"] == "cost-agent"

    # Also add an older cost receipt (no agent, no gate, only estimate.cost_usd)
    store = Store(state)
    _save_request(
        store,
        "gv-legacy-row",
        sql="SELECT 99",
        sql_hash="h-legacy",
        created_at=iso(now_utc() - timedelta(minutes=10)),
        gate_cost=None,
        estimate={"cost_usd": 0.75},
        agent=None,
    )

    pending = core.list_pending_approvals(settings)["pending"]
    by_id = {p["receipt_id"]: p for p in pending}
    assert by_id[run_res["receipt_id"]]["requester"] == "cost-agent"
    assert by_id[run_res["receipt_id"]]["estimated_cost_usd"] == pytest.approx(0.45)
    assert by_id["gv-legacy-row"]["requester"] == "unknown"
    assert by_id["gv-legacy-row"]["estimated_cost_usd"] == pytest.approx(0.75)

    # Direct approval of the legacy receipt removes it cleanly
    assert core.approve(settings, "gv-legacy-row")["status"] == "ok"
    remaining_ids = [p["receipt_id"] for p in core.list_pending_approvals(settings)["pending"]]
    assert remaining_ids == [run_res["receipt_id"]]

    with (
        use(Identity("check-agent")),
        core._engine(settings, None) as (conn, engine),
        pytest.raises(features.Blocked) as stopped,
    ):
        features._gated_run(settings, conn.name, engine, "SELECT COUNT(id) FROM items", "check")
    assert stopped.value.result["status"] == "needs_approval"
    newest = core.list_pending_approvals(settings)["pending"][0]
    assert newest["receipt_id"] == stopped.value.result["receipt_id"]
    assert newest["requester"] == "check-agent"


def test_actual_cost_gate_and_forged_and_runaway_approvals(state):
    settings = load_settings()
    store = Store(state)
    now = now_utc()

    # Neither a rehearsal nor a cheaper query covers a more expensive run.
    _save_request(store, "rehearsal", action="rehearse", sql_hash="a", gate_cost=None, reason="velocity")
    _save_request(store, "full", sql_hash="a")
    store.approve("rehearsal")
    for name, cost in [("low", 0.30), ("high", 0.90)]:
        _save_request(store, name, sql_hash="b", gate_cost=cost)
    store.approve("low")
    _save_request(store, "covered", sql_hash="b", gate_cost=0.20)

    # An approval without a matching audit entry must be ignored.
    _save_request(store, "unaudited", sql_hash="c")
    approval = {"receipt_id": "unaudited", "sql_hash": "c", "connection": "default",
                "approved_at": iso(now), "expires_at": iso(now + APPROVAL_TTL), "max_cost_usd": 1.0}
    (store.approvals_dir / "unaudited.json").write_text(json.dumps(approval), encoding="utf-8")

    # An earlier approval cannot clear a subsequent velocity request.
    _save_request(store, "velocity", sql_hash="b", reason="velocity", agent=None, runaway={"agent": "speedy"})
    assert {p["receipt_id"] for p in core.list_pending_approvals(settings)["pending"]} == {
        "velocity", "unaudited", "high", "full",
    }
    store.approve("velocity")
    assert {p["receipt_id"] for p in core.list_pending_approvals(settings)["pending"]} == {"unaudited", "high", "full"}


def test_list_never_mutates_and_rejects_id_or_note(state, capsys):
    store = Store(state)
    rid = "gv-20261230-100000-run-2222222222222222"
    _save_request(store, rid, gate_cost=0.80)
    before = _snapshot(state)

    assert main(["approve", "--list"]) == 0
    capsys.readouterr()
    assert _snapshot(state) == before

    bad_invocations = [
        ["approve", "--list", rid],
        ["approve", rid, "--list"],
        ["approve", "--list", "--note", "looks good"],
        ["approve", "--list", "--note", ""],
        ["approve", "--list", rid, "--note", "looks good"],
        ["approve"],
    ]
    for argv in bad_invocations:
        with pytest.raises(SystemExit) as excinfo:
            main(argv)
        assert excinfo.value.code == 2
        capsys.readouterr()
        assert _snapshot(state) == before
        assert not list(store.approvals_dir.glob("*.json"))


def test_ordinary_approve_invocation_preserved(state, capsys):
    store = Store(state)
    rid = "gv-20261230-100000-run-3333333333333333"
    _save_request(store, rid, gate_cost=0.60)

    assert main(["approve", rid, "--note", "reviewed by human", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["status"] == "ok"
    assert res["approval"]["receipt_id"] == rid
    assert res["approval"]["note"] == "reviewed by human"

    assert main(["approve", "--list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["pending"] == []


def test_avoids_n_plus_1_audit_reads(state, monkeypatch):
    settings = load_settings()
    store = Store(state)
    now = now_utc()
    for i in range(15):
        _save_request(
            store,
            f"gv-bulk-{i:02d}",
            sql=f"SELECT {i}",
            sql_hash=f"h-bulk-{i:02d}",
            created_at=iso(now - timedelta(minutes=i + 1)),
        )
    assert core.approve(settings, "gv-bulk-00")["status"] == "ok"
    assert core.approve(settings, "gv-bulk-01")["status"] == "ok"

    calls = 0
    original = Store._audit_index

    def spy(self):
        nonlocal calls
        calls += 1
        return original(self)

    monkeypatch.setattr(Store, "_audit_index", spy)
    res = core.list_pending_approvals(settings)
    assert res["count"] == 13
    assert calls == 1


def test_connection_filter(state, capsys):
    store = Store(state)
    now = now_utc()
    _save_request(store, "gv-conn-a", connection="warehouse_a", created_at=iso(now - timedelta(minutes=2)))
    _save_request(store, "gv-conn-b", connection="warehouse_b", created_at=iso(now - timedelta(minutes=1)))

    assert main(["approve", "--list", "--json"]) == 0
    all_ids = [p["receipt_id"] for p in json.loads(capsys.readouterr().out)["pending"]]
    assert all_ids == ["gv-conn-b", "gv-conn-a"]

    assert main(["-c", "warehouse_a", "approve", "--list", "--json"]) == 0
    only_a = [p["receipt_id"] for p in json.loads(capsys.readouterr().out)["pending"]]
    assert only_a == ["gv-conn-a"]

    assert main(["-c", "warehouse_c", "approve", "--list", "--json"]) == 0
    none_c = json.loads(capsys.readouterr().out)
    assert none_c["pending"] == []
    assert "warehouse_c" in none_c["message"]
