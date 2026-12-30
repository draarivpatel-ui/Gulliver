"""A Pydantic AI agent that answers a question with Gulliver through MCP.

From ``examples/pydantic_ai``::

    gulliver demo demo.duckdb --events 100000
    python -m pip install -r requirements.txt
    python agent.py

The model is a setting: ``--model NAME`` (default ``ollama:llama3.1`` or
``GULLIVER_EXAMPLE_MODEL``). Pydantic AI also accepts ``anthropic:claude-sonnet-5-6``
and other providers once their key is set.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "gulliver.toml"
DEFAULT_MODEL = os.environ.get("GULLIVER_EXAMPLE_MODEL", "ollama:llama3.1")
DEFAULT_QUESTION = (
    "Which countries have the most purchases? Use Gulliver to inspect the tables, check the "
    "cost, rehearse on a small sample, run the query inside the budget, and show me the receipt."
)
SYSTEM_PROMPT = """You are a data analyst working on a database through Gulliver.
Use the Gulliver MCP tools before you run any SQL:
1. gulliver_status to see the connection and budget.
2. gulliver_inspect to learn the tables and columns.
3. gulliver_preflight to estimate bytes and cost.
4. gulliver_rehearse for a small sample when preflight asks for it.
5. gulliver_run to run the query inside the budget.
6. gulliver_receipt to show the proof of the run.
Answer in a few sentences, with the numbers the query returned and the receipt id."""


def set_ollama_default(model_name: str) -> None:
    """Pydantic AI reads OLLAMA_BASE_URL; use the local Ollama address when it is not set."""
    if model_name.startswith("ollama:"):
        os.environ.setdefault("OLLAMA_BASE_URL", "http://localhost:11434/v1")


def build_mcp_toolset(config_path: Path = DEFAULT_CONFIG, database: str | None = None,
                      python: str = sys.executable) -> Any:
    """The Gulliver stdio MCP server as a Pydantic AI toolset."""
    from pydantic_ai.mcp import MCPToolset, StdioTransport

    env = {**os.environ, "GULLIVER_CONFIG": str(Path(config_path).resolve())}
    if database:
        env["GULLIVER_DSN"] = str(Path(database).resolve())
    transport = StdioTransport(
        command=python,
        args=["-m", "gulliver.cli", "mcp", "--toolset", "core"],
        env=env,
        cwd=str(HERE),
    )
    return MCPToolset(transport)


def build_agent(model_name: str = DEFAULT_MODEL, config_path: Path = DEFAULT_CONFIG,
                database: str | None = None) -> Any:
    from pydantic_ai import Agent

    set_ollama_default(model_name)
    return Agent(
        model_name,
        instructions=SYSTEM_PROMPT,
        toolsets=[build_mcp_toolset(config_path, database)],
    )


async def ask(question: str, *, model_name: str = DEFAULT_MODEL, config_path: Path = DEFAULT_CONFIG,
              database: str | None = None, agent: Any = None) -> str:
    """Run one question and return the agent's final text."""
    agent = agent or build_agent(model_name, config_path, database)
    async with agent:
        result = await agent.run(question)
    output = result.output
    print(output)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A Pydantic AI agent with Gulliver over MCP.")
    parser.add_argument("question", nargs="?", default=DEFAULT_QUESTION)
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Pydantic AI model name (default: ollama:llama3.1)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="gulliver.toml (default: this folder)")
    parser.add_argument("--database", default=None, help="DuckDB file (default: the path in gulliver.toml)")
    args = parser.parse_args(argv)
    asyncio.run(ask(args.question, model_name=args.model, config_path=args.config, database=args.database))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
