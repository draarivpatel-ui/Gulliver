"""The Pydantic AI example: settings and a FunctionModel run over the real Gulliver MCP server (#348)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

AGENT_PATH = Path(__file__).resolve().parents[1] / "examples" / "pydantic_ai" / "agent.py"


def _agent():
    spec = importlib.util.spec_from_file_location("pydantic_ai_example_agent", AGENT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


agent = _agent()

GOOD_SQL = ("select u.country, count(*) as n from events e join users u on e.user_id = u.user_id "
            "where e.event_type = 'buy' group by 1")


def test_the_model_is_a_setting(monkeypatch):
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    agent.set_ollama_default("openai:gpt-4o")
    assert "OLLAMA_BASE_URL" not in __import__("os").environ
    agent.set_ollama_default("ollama:llama3.1")
    assert __import__("os").environ["OLLAMA_BASE_URL"] == "http://localhost:11434/v1"
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://other:1234/v1")
    agent.set_ollama_default("ollama:llama3.1")
    assert __import__("os").environ["OLLAMA_BASE_URL"] == "http://other:1234/v1"


def test_the_default_model_and_config_path_exist():
    assert agent.DEFAULT_MODEL == "ollama:llama3.1"
    assert agent.DEFAULT_CONFIG.is_file()
    text = agent.DEFAULT_CONFIG.read_text(encoding="utf-8")
    assert 'engine = "duckdb"' in text and "demo.duckdb" in text


def test_a_function_model_goes_through_the_real_mcp_server(demo_db, state, tmp_path):
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    config = tmp_path / "gulliver.toml"
    config.write_text(
        f'state_dir = "{(tmp_path / "state").as_posix()}"\n'
        f'[connections.local]\nengine = "duckdb"\npath = "{Path(demo_db).as_posix()}"\n',
        encoding="utf-8",
    )
    seen: list[list[object]] = []

    def model_fn(messages, info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        assert any("gulliver_run" in str(getattr(tool, "name", "")) for tool in info.function_tools)
        if len(seen) == 1:
            return ModelResponse(parts=[ToolCallPart("gulliver_run", {"sql": GOOD_SQL})])
        return ModelResponse(parts=[TextPart("Here is the answer and the receipt.")])

    async def go():
        toolset = agent.build_mcp_toolset(config, None)
        pai_agent = Agent(FunctionModel(model_fn), instructions=agent.SYSTEM_PROMPT, toolsets=[toolset])
        async with pai_agent:
            result = await pai_agent.run("Which countries have the most purchases?")
        return result

    result = asyncio.run(go())
    assert result.output == "Here is the answer and the receipt."
    assert len(seen) == 2
    tool_return = next(part for message in seen[1] for part in getattr(message, "parts", [])
                       if type(part).__name__ == "ToolReturnPart")
    assert tool_return.tool_name == "gulliver_run"
    content = tool_return.content
    assert isinstance(content, dict) and content["status"] == "ok"
    assert content["receipt_id"].startswith("gv-")
    assert content["preview"]
