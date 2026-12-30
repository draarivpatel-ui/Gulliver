# Pydantic AI agent with Gulliver

A small [Pydantic AI](https://ai.pydantic.dev/) agent that answers a question about the
demo database through Gulliver. It lets the model go through the whole loop: inspect the
tables, preflight the cost, rehearse on a small sample when asked, run the query inside
the budget, and show the receipt.

## Try it

From this folder (`examples/pydantic_ai`):

```bash
python -m pip install gulliver-mcp==0.9.0
gulliver demo demo.duckdb --events 100000
python -m pip install -r requirements.txt
ollama pull llama3.1
python agent.py
```

The default model is Ollama's `llama3.1`. Pick another model with `--model NAME` or
`GULLIVER_EXAMPLE_MODEL`, for example `--model anthropic:claude-sonnet-5-6` after setting
`ANTHROPIC_API_KEY`. Pydantic AI reads `OLLAMA_BASE_URL` for Ollama; the example sets it to
`http://localhost:11434/v1` when it is not set.

Ask your own question:

```bash
python agent.py "Which event types are most common, and what are their total amounts?"
```

You should see the agent call `gulliver_status`, `gulliver_inspect`, `gulliver_preflight`,
maybe `gulliver_rehearse` (on a larger `--events` demo), `gulliver_run` and
`gulliver_receipt`. The final answer names the numbers and the receipt id. Any run,
rehearsal or preflight is saved in `.gulliver/` (local ledger and receipts); delete it
and `demo.duckdb` to reset the example.

## How it works

- `gulliver.toml` connects `local` to `demo.duckdb` with a small budget.
- `agent.py` starts `gulliver mcp --toolset core` as a stdio MCP server with Pydantic AI's
  `MCPToolset` and `StdioTransport`. The core tool set is `gulliver_status`,
  `gulliver_inspect`, `gulliver_lint`, `gulliver_fix`, `gulliver_preflight`,
  `gulliver_rehearse`, `gulliver_run` and `gulliver_receipt`.
- The example tells the model to use the tools in that order and to end with the receipt.
  Budget checks happen inside Gulliver, so the model cannot skip them.
- With a paid warehouse, a query over `approval_over_usd` answers `needs_approval`; tell
  the model to ask you, or set `[approval] channel = "elicitation"` in `gulliver.toml`
  when the MCP client supports elicitation.

## Versions tested with

- Gulliver 0.9.0
- Python 3.12 / 3.14
- `pydantic-ai==2.85.0`
- Ollama with `llama3.1`

What was checked: `tests/test_pydantic_ai_example.py` runs Pydantic AI's `FunctionModel`
through the real Gulliver MCP server on the demo database and checks that the model's
tool call to `gulliver_run` comes back `ok` with rows and a receipt id, then the agent
prints the final answer. The live Ollama model run was not checked here (no Ollama server).
