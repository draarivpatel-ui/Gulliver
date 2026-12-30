"""The LangGraph example's approval interceptor and its real MCP flow (#347)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

AGENT_PATH = Path(__file__).resolve().parents[1] / "examples" / "langgraph" / "agent.py"


def _agent():
    spec = importlib.util.spec_from_file_location("langgraph_example_agent", AGENT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


agent = _agent()

NEEDS = {
    "status": "needs_approval",
    "receipt_id": "gv-20261230-000000-run-abc123",
    "sql": "select u.country, count(*) from events e join users u on e.user_id = u.user_id group by 1",
    "estimate": {"cost_usd": 4.2, "bytes": 4_200_000},
    "gate": {"cost_for_gate_usd": 4.2},
    "next_step": "Ask the human to approve.",
}
OK = {"status": "ok", "receipt_id": "gv-20261230-000001-run-def456", "preview": [{"country": "NL", "n": 10}]}


class FakeRequest:
    def __init__(self, name):
        self.name = name
        self.args = {}


def test_result_json_reads_every_answer_shape():
    assert agent.result_json(NEEDS)["status"] == "needs_approval"
    assert agent.result_json('{"status": "ok"}')["status"] == "ok"
    call_result = SimpleNamespace(structuredContent=OK)
    assert agent.result_json(call_result)["status"] == "ok"
    text_result = SimpleNamespace(structured_content=None, content=[{"type": "text", "text": '{"status": "ok"}'}])
    assert agent.result_json(text_result)["status"] == "ok"
    tool_message = SimpleNamespace(artifact={"structured_content": OK}, content=[{"type": "text", "text": "{}"}])
    assert agent.result_json(tool_message)["status"] == "ok"
    assert agent.result_json(SimpleNamespace(content="not json")) == {}


def test_needs_approval_needs_both_status_and_receipt():
    assert agent.needs_approval(NEEDS) is True
    assert agent.needs_approval(OK) is False
    assert agent.needs_approval({"status": "needs_approval"}) is False


def test_the_prompt_shows_the_receipt_sql_and_cost():
    prompt = agent.approval_prompt(NEEDS)
    assert NEEDS["receipt_id"] in prompt
    assert "select u.country" in prompt
    assert "$4.20" in prompt
    assert "[y/N]" in prompt


def test_interceptor_asks_and_retries_once_after_approval():
    seen, approved = [], []
    interceptor = agent.make_interceptor(lambda prompt: (seen.append(prompt), True)[1], approved.append)
    answers = [NEEDS, OK]
    calls = []

    async def handler(request):
        calls.append(request.name)
        return {"structured_content": answers[len(calls) - 1]}

    result = asyncio.run(interceptor(FakeRequest("gulliver_run"), handler))
    assert agent.result_json(result)["status"] == "ok"
    assert calls == ["gulliver_run", "gulliver_run"]
    assert approved == [NEEDS["receipt_id"]]
    assert len(seen) == 1 and NEEDS["receipt_id"] in seen[0]


def test_interceptor_keeps_the_answer_when_the_human_declines():
    seen, approved = [], []
    interceptor = agent.make_interceptor(lambda prompt: (seen.append(prompt), False)[1], approved.append)

    async def handler(request):
        return {"structured_content": NEEDS}

    result = asyncio.run(interceptor(FakeRequest("gulliver_run"), handler))
    assert agent.result_json(result)["status"] == "needs_approval"
    assert approved == [] and len(seen) == 1


def test_interceptor_ignores_other_tools_and_answers():
    interceptor = agent.make_interceptor(lambda prompt: pytest.fail("must not ask"), lambda rid: pytest.fail("no approve"))
    calls = []

    async def handler(request):
        calls.append(request.name)
        return {"structured_content": OK}

    asyncio.run(interceptor(FakeRequest("gulliver_run"), handler))
    asyncio.run(interceptor(FakeRequest("gulliver_preflight"), handler))
    assert calls == ["gulliver_run", "gulliver_preflight"]


def test_build_connection_sets_the_config_and_the_demo_server(tmp_path):
    config = tmp_path / "gulliver.toml"
    config.write_text("", encoding="utf-8")
    demo = agent.build_connection(config)
    assert demo["transport"] == "stdio" and demo["args"][0].endswith("billed_server.py")
    assert demo["env"]["GULLIVER_CONFIG"] == str(config.resolve())
    real = agent.build_connection(config, tmp_path / "a.duckdb", demo_billing=False)
    assert real["args"][:3] == ["-m", "gulliver.cli", "mcp"]
    assert real["env"]["GULLIVER_DSN"] == str((tmp_path / "a.duckdb").resolve())


GOOD_SQL = ("select u.country, count(*) as n from events e join users u on e.user_id = u.user_id "
            "where e.event_type = 'buy' group by 1")


def test_real_mcp_run_asks_then_approves_on_the_demo_database(demo_db, state, tmp_path):
    pytest.importorskip("langchain_mcp_adapters")
    from langchain_mcp_adapters.client import MultiServerMCPClient

    config = tmp_path / "gulliver.toml"
    config.write_text(
        f'state_dir = "{(tmp_path / "state").as_posix()}"\n'
        f"[connections.local]\nengine = \"duckdb\"\npath = \"{Path(demo_db).as_posix()}\"\n"
        "[budget]\nmax_query_usd = 100.0\napproval_over_usd = 1.0\nrehearse_over_usd = 1000.0\nday_usd = 100.0\n",
        encoding="utf-8",
    )
    asked: list[str] = []
    approved: list[str] = []

    async def run_query():
        client = MultiServerMCPClient(
            {"gulliver": agent.build_connection(config, None, demo_billing=True)},
            tool_interceptors=[agent.make_interceptor(lambda prompt: (asked.append(prompt), True)[1],
                                                      lambda rid: (approved.append(rid), agent.approve_receipt(config, rid)))],
        )
        tools = await client.get_tools()
        run_tool = next(t for t in tools if t.name == "gulliver_run")
        return await run_tool.ainvoke({"type": "tool_call", "id": "call-1", "name": "gulliver_run",
                                       "args": {"sql": GOOD_SQL}})

    result = asyncio.run(run_query())
    payload = agent.result_json(result)
    assert payload["status"] == "ok"
    assert payload["approval"]["receipt_id"] in approved
    assert payload["approval"]["receipt_id"] in asked[0]
    assert payload["preview"]
