# Budgets and receipts

Did the query run? What did it cost? Which limit stopped it? Gulliver saves a receipt for each
preflight, rehearsal and run. You can read it without running the SQL again.

## Why did a free query stop?

DuckDB costs $0, but a scan can still be too big. In an empty folder, save this as `gulliver.toml`.

```toml
[budget]
max_bytes = 1024
```

Run these commands in that folder. The output is shortened. Your receipt ID will differ.

```console
$ gulliver demo demo.duckdb --events 100000
    "events": 100000,

$ gulliver --dsn demo.duckdb run "SELECT sum(amount) FROM events"
# Gulliver receipt `gv-20261230-030421-run-703ccf6426dc082d`

**run** on `default` (duckdb) - **BLOCKED**

$ gulliver receipt latest
## Gate

- Blocked: estimated scan 781.2 KB is over the limit 1.0 KB
```

Gulliver blocked the query before it ran (exit 2). The receipt shows the SQL, connection, estimate,
decision and next step. A completed run adds time, rows, bytes and cost where known. It also shows
any approval and compares rehearsal predictions with actual results.

Replace `latest` with an ID to read a specific receipt. Markdown is the default. Use `--format json`
for scripts, `--format html` for a page you can mail or print, and `-o PATH` to save a copy.

```bash
gulliver receipt --list --limit 3
gulliver receipt --list --status needs_approval --action run
gulliver receipt latest --format html -o receipt.html
```

`--list` shows the last 20 receipts, newest first. Change that with `--limit` or filter by `--status`,
`--action` and `--connection`.

## What is in a receipt

- The action, the status, the connection and the SQL with its fingerprint.
- Preflight and rehearsal: the estimate and how exact it is, the samples, and the prediction for 100%.
- Run: what was really read and returned, next to what was predicted.
- Check and diff: the checks that ran and the rows that differ.
- Any human approval, with the note.

## Which limits apply?

Set limits under `[budget]` in `gulliver.toml`. The table shows the defaults.

| Status | What happened | What to do |
|---|---|---|
| `block` | The query would exceed `max_query_usd` ($1), `day_usd` ($10), `max_bytes` (500 GiB) or `max_runtime_s` (900 seconds predicted). | Scan less data or wait for the budget to reset. Approval cannot lift these limits. |
| `needs_rehearsal` | The estimate exceeds `rehearse_over_usd` ($0.10) or, for free or unpriced scans, `rehearse_over_bytes` (10 GiB). | Rehearse the same SQL first. |
| `needs_approval` | The cost exceeds `approval_over_usd` ($0.25). [Fast spending or repeated runs](runaway.md) can also trigger this. | Give the human the receipt ID and wait. |

`session_usd` and `agent_day_usd` add optional hard limits. `max_output_rows` caps the preview
at 200 rows by default. It does not limit the scan.

For `needs_approval`, a human sees what waits with `gulliver approve --list`, checks the SQL and price, then
runs `gulliver approve <receipt_id>` in the same folder (`--note "checked with finance"` is kept with it). With simulated billing, the reply included this line.

```text
  "next_step": "The agent may now call gulliver_run with the same SQL (valid for 24 hours)."
```

Retry on the same connection. If the cost rises above the approved amount, ask again.

## What the agent sees over MCP

`gulliver_run` returns `status`, `next_step` and `receipt_id`. Pass that ID to `gulliver_receipt` for
Markdown. With `format` set to `json`, read `receipt.status` for the original decision. In the example,
the lookup returns `ok` and the run says `block`. The agent has no approval tool. A human can also
enable an [approval form in the MCP client](mcp-native.md).

## Has the receipt changed?

```console
$ gulliver audit verify
  "status": "ok",
  "problems": [],
```

Gulliver checks two hash chains in `.gulliver/`. One records spending. The other records the hash of
each receipt and approval. Each entry links to the previous one. Gulliver recomputes the hashes and
checks the files. An edit or an unexpected deletion gives `fail` (exit 4).

Anyone who can write the folder can rebuild an unkeyed chain. Set `GULLIVER_AUDIT_KEY` where the agent
cannot read it. Even a keyed chain can lose its last entries. For each nonempty chain, save its last
hash (`ledger.head` or `receipts.head`) outside the folder. Later, use `--head` once per saved hash
to check that the chain still includes it.

## Limits

- Receipts are files in `./.gulliver/` of the folder you work in. `gulliver receipt` runs no SQL.
- `gulliver prune --older-than 30d --keep-last 50` removes old receipts and expired approvals. Add `--dry-run` to
  see first what it would remove.
