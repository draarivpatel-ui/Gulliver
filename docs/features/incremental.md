# `gulliver incremental`

**The problem.** Your hourly job reads every event again. Can it skip a full rebuild? A model can run
incrementally if you can find new or changed rows and update just the results they affect.

Give Gulliver the model's `SELECT` or use `-f` for a SQL file. It suggests SQL and estimates how many
rows you can skip. It never writes to your tables.

## One row per event

Start in an empty directory. The demo has one event per second.

```bash
gulliver demo demo.duckdb --events 100000
```

<details>
<summary>Demo output</summary>

```json
{
  "status": "ok",
  "path": "demo.duckdb",
  "created": true,
  "tables": {
    "events": 100000,
    "users": 100000
  },
  "next_step": "Try: gulliver --dsn demo.duckdb inspect"
}
```

</details>

```bash
gulliver --dsn demo.duckdb incremental "SELECT event_id, ts FROM events" \
  --time-column ts --unique-key event_id --period 1h --lookback 0
```

```text
Strategy: append

-- incremental SQL
SELECT
  event_id,
  ts
FROM (SELECT * FROM events WHERE ts > :last_loaded_at) AS events
```

<details>
<summary>Generated dbt model</summary>

```sql
-- dbt model
{{
  config(
    materialized='incremental',
    incremental_strategy='merge',
    unique_key='event_id'
  )
}}

{% if is_incremental() %}
SELECT
  event_id,
  ts
FROM (SELECT * FROM events WHERE ts > (SELECT MAX(ts) FROM {{ this }})) AS events
{% else %}
SELECT event_id, ts FROM events
{% endif %}
```

</details>

```text
savings: Each run would read about 3,600 of 100,000 source rows (96.4% fewer).

next: Review the generated SQL, then prove it with gulliver_diff: compare the full model with the incremental result for the same period.
```

- The **time column** (`--time-column ts`) tells Gulliver which source rows are new. Here `append` reads
  events after `:last_loaded_at`, the latest timestamp already loaded. It misses late events with older timestamps.
- The **unique key** (`--unique-key event_id`) identifies one output row. With a key, the dbt model
  uses `merge` to replace a matching row. Without one, it appends each row it reads. Separate key columns
  with commas.
- `--period 1h --lookback 0` counts events in the last hour of the data. The defaults are one day plus
  one extra period. Use `--no-savings` to skip the count.

For daily totals, `partition_overwrite` rebuilds recent days. `--lookback` sets how many extra batches
dbt rebuilds for late data. It does not move the `append` cutoff. For totals by user, `merge_recompute`
reads the full history of users with new events. That can cost more than the row estimate suggests.

## Strategies

| Strategy | When | What it generates |
|---|---|---|
| `append` | no aggregation | read only the rows newer than the target's latest one |
| `partition_overwrite` | grouped by a time grain | dbt `microbatch` config: recompute the recent periods plus `--lookback` |
| `merge_recompute` | grouped (or windowed) by an entity key | recompute the keys that got new rows, merge on the key |
| `not_safe` | `LIMIT`, totals over everything, windows without `PARTITION BY` | keeps the full rebuild and says why (`status: warn`) |

## When to keep the full rebuild

```bash
gulliver --dsn demo.duckdb incremental "SELECT event_id, ts FROM events LIMIT 10" --time-column ts
```

```text
Strategy: not_safe
  reason: The model has a LIMIT, so new rows can change which rows are kept.

next: Keep the full rebuild: The model has a LIMIT, so new rows can change which rows are kept.
```

A total over all rows or a window without `PARTITION BY` also gives `not_safe`. If Gulliver cannot
find a time column by name, pass `--time-column`. This command does not support SQLite or ClickHouse.

## What an agent sees

The MCP tool `gulliver_incremental` requires only `sql`. Optional arguments are `time_column`,
`unique_key` (a list), `period`, `lookback` and `connection`. The CLI shows the same fields with `--json`.

Read `strategy`, `notes` and `next_step`. On `ok`, look for `incremental_sql`, a `dbt_model` when possible
and `savings` with a connection. Compare the full and incremental results for the same period with
`gulliver_diff`. On `not_safe`, the agent gets `status: warn` and `reasons` instead of a rewrite.
