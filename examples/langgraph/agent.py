"""A LangGraph agent that asks a human before Gulliver runs an expensive query.

Read the README in this folder for setup. In short, from ``examples/langgraph``::

    gulliver demo demo.duckdb --events 100000
    python -m pip install -r requirements.txt
    ollama pull llama3.1
    python agent.py

The model is a setting: ``--model NAME`` (or ``GULLIVER_EXAMPLE_MODEL``) picks the
Ollama model. The agent loads the Gulliver MCP server through LangChain's MCP
adapter. A tool interceptor watches ``gulliver_run``: when Gulliver answers
``needs_approval``, the example asks the human, runs ``gulliver approve <id>``
and lets the agent try the run again.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "gulliver.toml"
DEFAULT_MODEL = os.environ.get("GULLIVER_EXAMPLE_MODEL", "llama3.1")
DEFAULT_QUESTION = (
    "Which countries have the most purchases? Inspect the tables, preflight a query, "
    "run it through Gulliver, and show me the receipt."
)
SYSTEM_PROMPT = """You are a careful data analyst working on a database through Gulliver.
Call the Gulliver MCP tools before you run any SQL:
1. gulliver_status to see the connection.
2. gulliver_inspect to learn the tables and columns.
3. gulliver_preflight to estimate bytes and cost.
4. gulliver_run to run the query inside the budget. If it answers needs_approval, the app asks the human;
   then call gulliver_run again.
5. gulliver_receipt to show the proof of the run.
Answer in a few sentences and include the receipt id."""

Question = str
Ask = Callable[[str], bool]
Approve = Callable[[str], None]
Handler = Callable[[Any], Awaitable[Any]]


def result_json(result: Any) -> dict[str, Any]:
    """Return the JSON object in a Gulliver MCP tool answer.

    Accepts an ``mcp`` CallToolResult (structured content or a JSON text block),
    a LangChain ToolMessage, a dict, or a JSON string.
    """
    if isinstance(result, dict):
        return _unwrap(result)
    if isinstance(result, str):
        try:
            value = json.loads(result)
        except ValueError:
            return {}
        return _unwrap(value) if isinstance(value, dict) else {}
    for attr in ("structuredContent", "structured_content"):
        structured = getattr(result, attr, None)
        if isinstance(structured, dict):
            return _unwrap(structured)
    artifact = getattr(result, "artifact", None)
    if isinstance(artifact, dict):
        return _unwrap(artifact)
    content = getattr(result, "content", None)
    if isinstance(content, str):
        return result_json(content)
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                payload = result_json(block.get("text", ""))
                if payload:
                    return payload
            text = getattr(block, "text", None)
            if isinstance(text, str):
                payload = result_json(text)
                if payload:
                    return payload
    text = getattr(result, "text", None)
    return result_json(text) if isinstance(text, str) else {}


def _unwrap(payload: dict[str, Any]) -> dict[str, Any]:
    """LangChain's MCP adapter nests the structured result under ``structured_content`` in ToolMessage.artifact."""
    if "status" not in payload and isinstance(payload.get("structured_content"), dict):
        return _unwrap(payload["structured_content"])
    return payload


def needs_approval(result: Any) -> bool:
    payload = result_json(result)
    return payload.get("status") == "needs_approval" and bool(payload.get("receipt_id"))


def approval_prompt(result: Any) -> str:
    """The question shown to the human when Gulliver asks for approval."""
    payload = result_json(result)
    lines = [
        "Gulliver needs your approval before it runs this query.",
        f"  receipt: {payload.get('receipt_id', '?')}",
        f"  SQL: {str(payload.get('sql', '')).strip()}",
    ]
    estimate = payload.get("estimate") or {}
    gate = payload.get("gate") or {}
    if estimate:
        cost = estimate.get("cost_usd")
        if cost is not None:
            lines.append(f"  estimated cost: ${cost:.4f}")
        if estimate.get("bytes") is not None:
            lines.append(f"  estimated scan: {estimate['bytes'] / 1e6:.1f} MB")
    if gate.get("cost_for_gate_usd") is not None:
        lines.append(f"  price for the gate: ${gate['cost_for_gate_usd']:.4f}")
    lines.append("Approve this run? [y/N] ")
    return "\n".join(lines)


def approve_receipt(config_path: Path, receipt_id: str) -> None:
    """Run the human-only CLI command that approves one receipt."""
    command = [sys.executable, "-m", "gulliver.cli", "--config", str(config_path), "approve", receipt_id]
    done = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    if done.returncode != 0:
        raise RuntimeError(f"gulliver approve {receipt_id} failed: {(done.stderr or done.stdout).strip()}")


def ask_on_terminal(prompt: str) -> bool:
    try:
        return input(prompt).strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def make_interceptor(ask: Ask = ask_on_terminal, approve: Approve | None = None) -> Any:
    """Build the LangChain MCP tool interceptor that asks the human on ``needs_approval``."""

    class ApprovalInterceptor:
        """Ask the human when ``gulliver_run`` answers ``needs_approval``, then retry once."""

        async def __call__(self, request: Any, handler: Handler) -> Any:
            result = await handler(request)
            if getattr(request, "name", "") != "gulliver_run" or not needs_approval(result):
                return result
            receipt_id = str(result_json(result)["receipt_id"])
            if not ask(approval_prompt(result)):
                print(f"Run declined. A human can approve it later with: gulliver approve {receipt_id}")
                return result
            if approve is None:
                raise RuntimeError("no approve callback configured")
            approve(receipt_id)
            print(f"Approved {receipt_id}; asking Gulliver to run the query again.")
            return await handler(request)

    return ApprovalInterceptor()


def build_connection(config_path: Path = DEFAULT_CONFIG, database: str | None = None,
                     demo_billing: bool = True, python: str = sys.executable) -> dict[str, Any]:
    """The stdio MCP connection that starts the Gulliver server for LangChain."""
    env = {"GULLIVER_CONFIG": str(Path(config_path).resolve())}
    if database:
        env["GULLIVER_DSN"] = str(Path(database).resolve())
    if demo_billing:
        command, args = python, [str(HERE / "billed_server.py"), "--toolset", "core"]
    else:
        command, args = python, ["-m", "gulliver.cli", "mcp", "--toolset", "core"]
    return {
        "transport": "stdio",
        "command": command,
        "args": args,
        "cwd": str(HERE),
        "env": {**os.environ, **env},
    }


def build_model(model_name: str) -> Any:
    from langchain_ollama import ChatOllama

    return ChatOllama(model=model_name, temperature=0)


def build_agent(model: Any, tools: list[Any]) -> Any:
    from langgraph.prebuilt import create_react_agent

    return create_react_agent(model, tools, prompt=SYSTEM_PROMPT)


async def ask(question: Question, *, model_name: str = DEFAULT_MODEL, config_path: Path = DEFAULT_CONFIG,
              database: str | None = None, demo_billing: bool = True, ask_human: Ask = ask_on_terminal,
              approve: Approve | None = None) -> str:
    """Run one question through LangGraph and the Gulliver MCP server; return the final answer."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    def approve_one(receipt_id: str) -> None:
        (approve or (lambda rid: approve_receipt(config_path, rid)))(receipt_id)

    client = MultiServerMCPClient(
        {"gulliver": build_connection(config_path, database, demo_billing)},
        tool_interceptors=[make_interceptor(ask_human, approve_one)],
    )
    tools = await client.get_tools()
    agent = build_agent(build_model(model_name), tools)
    outcome = await agent.ainvoke({"messages": [{"role": "user", "content": question}]})
    message = outcome["messages"][-1]
    answer = message.content if isinstance(message.content, str) else str(message.content)
    print(answer)
    return answer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A LangGraph agent with Gulliver and human approval.")
    parser.add_argument("question", nargs="?", default=DEFAULT_QUESTION)
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Ollama model name (default: llama3.1 or GULLIVER_EXAMPLE_MODEL)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="gulliver.toml (default: the one in this folder)")
    parser.add_argument("--database", default=None, help="DuckDB file (default: the path in gulliver.toml)")
    parser.add_argument("--no-demo-billing", action="store_true",
                        help="Use the real free DuckDB engine instead of the pretend $1/MB example price")
    args = parser.parse_args(argv)
    asyncio.run(ask(args.question, model_name=args.model, config_path=args.config, database=args.database,
                    demo_billing=not args.no_demo_billing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
