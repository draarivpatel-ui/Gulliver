# `gulliver check`: data quality in one scan

**The problem.** After a load you want to know that keys are unique, values are allowed, rows are not missing and
a table did not lose half its rows. Done by hand that is several queries and no history. `gulliver check` turns
all the checks into one aggregate statement, budget-gated like any other query, and records the row count for the
next run.

```bash
gulliver check events --unique event_id --not-null user_id,amount
gulliver check events --accepted "event_type=view|click|cart|buy" --range "amount=0:10000" --fresh ts=24h
gulliver check events --unique user_id --accepted "event_type=view|click" --samples 5
gulliver check events --not-null event_id --relationship user_id=users.user_id
gulliver check --all
```

MCP: `gulliver_check` (arguments `target`, `name`, `connection`, `where`, `unique`, `not_null`, `max_null`,
`accepted`, `ranges`, `fresh`, `relationships`, `min_rows`, `max_change_pct`, `samples`, `anomaly`).

## Checks

| Flag | What it checks |
|---|---|
| `--unique COL` | key must be unique; `a,b` is a composite key (repeatable) |
| `--not-null COL` | column has no NULLs (comma list, repeatable) |
| `--max-null COL=PCT` | at most PCT percent (0-100) of rows are NULL; `col=0` is the same as `--not-null` |
| `--accepted COL=a\|b\|c` | only these values are allowed (repeatable) |
| `--range COL=min:max` | numeric range, either side may be empty (repeatable) |
| `--fresh COL=24h` | newest value is at most this old (repeatable) |
| `--relationship COL=TABLE.COL` | every non-NULL value exists in the other table; `COL=SCHEMA.TABLE.COL` also works |
| `--min-rows N` | fail when fewer rows |
| `--max-change PCT` | fail when the row count moved more than PCT percent since the last check |
| `--where W` | filter the checked rows, for example on a partition column |

`--samples N` (0-20) adds one separately gated query per failed unique, accepted, range or relationship check to
show the most frequent offending values. Samples follow the connection result policy (mask, hash, deny) and the
untrusted-data envelope. `--max-null col=0` on an empty table fails: the rate is `null`, not 0% null.

## Checks in `gulliver.toml`

```toml
[checks.events]
target = "events"            # table or SELECT; defaults to the section name
connection = "local"         # optional
where = "ts >= current_date - 7"
unique = ["event_id"]        # composite key: ["event_id", ["user_id", "session_id"]]
not_null = ["user_id", "amount"]
accepted = { event_type = ["view", "click", "cart", "buy"] }
range = { amount = [0, 10000] }
fresh = { ts = "24h" }
min_rows = 1000
max_change_pct = 30
```

`gulliver check events` runs that section; command-line flags add to or override it. `gulliver check --all` runs
every configured section: it accepts `-c`/`--connection` and `--samples`, but no check flags.

## Example (demo database)

```bash
gulliver demo demo.duckdb --events 100000
gulliver check events --unique event_id --not-null user_id,amount --dsn demo.duckdb
```

```text
**check** on `default` (duckdb) - **OK**

## Data quality checks

| Check | Column | Result | Detail |
|---|---|---|---|
| row_count |  | pass | rows=100000 |
| unique | event_id | pass | failing_rows=0 |
| not_null | user_id | pass | failing_rows=0 |
| not_null | amount | pass | failing_rows=0 |

**Next step:** All checks passed.
```

The SQL is one `SELECT` with `COUNT(*)` and `COUNT(DISTINCT ...)` or `SUM(CASE ...)` per check, so it reads the
table once. Status is `fail` (exit code 4) when at least one check fails; this works in CI. When a table has no
requested checks, its row count is still recorded for the history, and `checks_requested: 0` plus `next_step`
say that no data-quality checks were requested.

## Anomaly checks and relationships

`--anomaly` (or `anomaly = true` in the check table) compares the row count, NULL rates and freshness with the
check's own last runs in `.gulliver/checks/`. A value outside the median/MAD band fails as `anomaly_volume`,
`anomaly_null_rate` or `anomaly_freshness`. No warehouse table is written and no extra query runs. Details:
[docs/features/anomaly-checks.md](anomaly-checks.md).

`--relationship` reads the other table with a `NOT EXISTS` sub-select in the same statement, so the read-only
gate and the budget estimate cover it. NULLs are not orphans; `--where` narrows only the checked table. The
correlated sub-select is tested on DuckDB; BigQuery and Snowflake may refuse it, and then the check returns the
engine's error. Composite-key serialization collisions remain tracked in #36.
