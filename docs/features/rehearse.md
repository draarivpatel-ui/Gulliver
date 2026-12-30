# `gulliver rehearse`: test a query on 1% and predict the full run

**The problem.** An estimate says a query might be big, but joins and skew make the planner's number wrong. You
want to know what the full query will return and cost before anyone runs it. `gulliver rehearse` runs the query
on small samples of the largest table, fits a growth curve and predicts the 100% result with a confidence range.

```bash
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
gulliver rehearse -f query.sql --fractions 0.01,0.03,0.1
gulliver rehearse "select ..." --adaptive --max-fraction 0.3
gulliver rehearse "select ..." --sample all --method bernoulli --seed 7
```

MCP: `gulliver_rehearse` (arguments `sql`, `connection`, `fractions`, `sample`, `method`, `adaptive`).

## Example (demo database)

```bash
gulliver demo demo.duckdb --events 100000
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id" --dsn demo.duckdb
```

```text
| Sample | Runtime | Output rows | Bytes | Money |
|---|---|---|---|---|
| 1% | 0.0047s | 1,844 | unknown | $0 |
| 3% | 0.0049s | 5,942 | unknown | $0 |
| 10% | 0.0087s | 20,147 | unknown | $0 |

**Prediction for 100%** (confidence: low)

- Runtime: 0.02s (range 0.01s - 0.03s)
- Output rows: 201,470 (range 100,735 - 402,940)
- Money: $0
- Growth exponent output_rows: 1.0 (1 = grows with the data)
```

The warnings say why it is low confidence and that the query multiplies rows (about 201,470 output rows from
100,000 input rows, 2x). A rehearsal never writes data, is budget-checked first, and logs a receipt for
`gulliver receipt`.

## How 1% can predict 100%

Each rung measures runtime, output rows and, where the engine reports it, bytes. Gulliver fits
`metric = a * fraction^k` in log-log space and reads the value at 100%.

- `k` near 1: grows with the data (scans, filters, key joins).
- `k` near 0: flat (aggregations).
- `k` above 1.3: grows faster than the data (a big sort, or a join between two sampled sides). Flagged.

Output rows use the SQL shape first (`prediction.output_rows.method`): `counting` for scans and filters,
`key_growth` for `GROUP BY` and `DISTINCT`, `fixed` for one-row aggregates and filled limits, `power_law`
otherwise (never `high`), and `none` with `reliable: false` for `HAVING`, `QUALIFY` or a filter on a window
function. A sample cannot tell how many groups pass those, so Gulliver says so instead of guessing.

## Options

- `--fractions 0.01,0.03,0.1`: sample sizes, smallest first (default `[0.01, 0.03, 0.1]`, at least two).
- `--sample largest` (default): sample only the first occurrence of the largest table; the others stay complete,
  which keeps key joins honest. `--sample all` samples every table and occurrence with its own seed: cheaper, but
  rougher for joins.
- `--method auto|system|bernoulli`: row (bernoulli) or block (system) sampling. `auto` uses bernoulli on DuckDB
  and for small tables, and system sampling on big BigQuery and Snowflake tables.
- `--seed N`: seed for repeatable sampling where the engine allows it.
- `--adaptive`: start at 1% and let each result decide the next step up to `--max-fraction` (default 0.3), instead
  of the fixed ladder. `adaptive.stopped` and `adaptive.why` say why it stopped.

## Limits

Block sampling can be skewed on clustered data; use `--method bernoulli` when that matters. On DuckDB a system
sample takes whole vectors and is not repeatable even with a seed, so `auto` uses bernoulli there. Extrapolating
10x always has uncertainty; Gulliver shows the range instead of hiding it. Databricks and Spark are not supported
yet. Method, weak spots and how to rerun it: [BENCHMARKS.md](../../BENCHMARKS.md).
