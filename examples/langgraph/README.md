# LangGraph agent that asks before it scans

This example is a small [LangGraph](https://langchain-ai.github.io/langgraph/) agent that
uses Gulliver through the official MCP adapter. It shows the interesting moment: a query
would cost more than the auto-approve limit, Gulliver answers `needs_approval`, the human
says yes, and only then does the agent run the query and show the receipt.

The example runs against the free demo database (DuckDB) with no account. DuckDB costs
$0.00, so `billed_server.py` starts the same Gulliver MCP server with the pretend
$1-per-MB price the test suite uses (`BilledDuckDB`). That is what makes a demo query
reach `approval_over_usd = 1.00`. With `--no-demo-billing` the example uses the real free
DuckDB engine instead (then no query needs approval).

## Try it

From this folder (`examples/langgraph`):

```bash
python -m pip install gulliver-mcp==0.9.0
gulliver demo demo.duckdb --events 100000
python -m pip install -r requirements.txt
ollama pull llama3.1
python agent.py
```

`agent.py` uses the Ollama model `llama3.1` by default. Pick another model with
`--model NAME` or the `GULLIVER_EXAMPLE_MODEL` setting. Any LangChain chat model works:
replace `build_model()` in `agent.py`.

Ask your own question:

```bash
python agent.py "Which event types are most common, and what are their total amounts?"
```

You should see the agent call `gulliver_status`, `gulliver_inspect`, `gulliver_preflight`
and `gulliver_run`. On a query that scans more than 1 MB, `gulliver_run` answers
`needs_approval` and the example prints the receipt id, SQL and cost and asks
`Approve this run? [y/N]`. Answer `y`: `agent.py` runs `gulliver approve <receipt_id>`
with the same `gulliver.toml`, retries `gulliver_run`, and the agent shows the rows and
the receipt. Answer `N`: the run does not happen and the human can approve it later with
`gulliver approve <receipt_id> --config gulliver.toml`.

To reset the example, delete `demo.duckdb` and `.gulliver/` (the local ledger of runs and
receipts) and create the demo database again.

## How it works

- `gulliver.toml` connects `local` to `demo.duckdb` and sets `approval_over_usd = 1.00`.
- `agent.py` loads the server with LangChain's MCP adapter (`langchain-mcp-adapters`):
  the tools are `gulliver_status`, `gulliver_inspect`, `gulliver_preflight`,
  `gulliver_rehearse`, `gulliver_run` and `gulliver_receipt` (`--toolset core`).
- A tool interceptor wraps `gulliver_run`. It reads the JSON answer, and when
  `status` is `needs_approval` it asks the human, calls `gulliver approve <id>`, and calls
  the tool once more. Every other answer goes straight back to the agent.
- `billed_server.py` starts the Gulliver MCP server with the demo price. It is the only
  demo-only part.

The same pattern works with a real warehouse: add `--no-demo-billing` (it uses the
`gulliver mcp --toolset core` command), set your connection in `gulliver.toml`, and keep
the interceptor. On a billed warehouse Gulliver answers `needs_approval` on its own when
the estimate is over `approval_over_usd`. With a client that supports MCP elicitation,
`[approval] channel = "elicitation"` in `gulliver.toml` shows the approval form inside
the client instead (see `docs/features/mcp-native.md`).

## Versions tested with

- Gulliver 0.9.0
- Python 3.12 / 3.14
- `langgraph==1.3.6`
- `langchain-mcp-adapters==0.3.2`
- `langchain-ollama==1.2.0`
- Ollama with `llama3.1`

What was checked: the approval interceptor and the JSON parsing have unit tests
(`tests/test_langgraph_example.py`). The full live model run was not checked in this
environment.
