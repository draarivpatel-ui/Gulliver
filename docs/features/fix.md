# `gulliver fix`: rewrite slow SQL, and say what each rewrite guarantees

**The problem.** An agent gets a lint finding but does not know how to rewrite the query safely. `gulliver fix`
rewrites the SQL and labels every change with what it guarantees, so a human or an agent can tell a same-rows
rewrite from one that changes the result on purpose.

```bash
gulliver fix "select event_type, count(*) from events where date(ts) = '2025-01-02' group by 1"
gulliver fix --mode all "select * from events where ts > '2025-01-01'"
gulliver fix --mode all --verify "select o.id from orders o where o.customer_id not in (select customer_id from blocked)"
gulliver fix --check models/            # exit 2 when a same-rows rewrite exists (CI)
gulliver fix --write models/ -c warehouse   # apply only same-rows rewrites, in place
```

MCP: `gulliver_fix` (arguments `sql`, `connection`, `dialect`, `mode`, `limit`, `verify`, `cases`, `seed`,
`timezone`).

## What "same rows" promises

Each change has a guarantee label:

- `same`: the rows are identical when the column type is known from connection metadata.
- `assumes`: same rows only if the column has that type (offered only with `--mode all`).
- `nulls`: same rows unless a NULL is involved.
- `changes`: the result changes on purpose (for example adding `LIMIT` or an approximate count).

`--mode safe` (default) offers only `same` rewrites. `--mode all` also offers the result-changing ones and the
`assumes` date rewrites; `--limit N` sets the row limit used when it adds one (`N` must be at least 1 and is
ignored in safe mode).

## Rewrites

| Rewrite | Rule | Guarantee | Default |
|---|---|---|---|
| `DATE(ts) = d`, `ts::date`, `TO_DATE(ts)`, `DATE_TRUNC(day/month/quarter/year, ts)`, `YEAR(ts)`, `EXTRACT(YEAR ...)` with `=`, `<`, `<=`, `>`, `>=`, `BETWEEN` becomes a range on the raw column | GV005 | `same` when the column is a DATE or TIMESTAMP without time zone | yes |
| the same, when the column type is unknown | GV005 | `assumes` | `mode=all` |
| `a.x NOT IN (SELECT y ...)` becomes `NOT EXISTS` | GV012 | `nulls` | `mode=all` |
| `COUNT(DISTINCT x)` becomes approximate distinct count | GV007 | `changes` (approximate) | `mode=all` |
| `UNION` becomes `UNION ALL` | GV009 | `changes` (keeps duplicates) | `mode=all` |
| unbounded `SELECT` gets `LIMIT n` | GV002 | `changes` (fewer rows) | `mode=all` |
| `DISTINCT` inside `IN (...)` or `EXISTS (...)` removed | GV034 | `same` | yes |

## Example (demo database)

```bash
gulliver demo demo.duckdb --events 100000
gulliver fix "select event_type, count(*) from events where date(ts) = '2025-01-02' group by 1" --dsn demo.duckdb
```

```text
GV005 [returns exactly the same rows]
  before: CAST(ts AS DATE) = '2025-01-02'
  after:  ts >= '2025-01-02' AND ts < '2025-01-03'
  why:    Filters the raw column ts by range, so partitions, indexes and min/max statistics can skip data. ts is TIMESTAMP, so the rows are the same.

-- fixed SQL
SELECT
  event_type,
  COUNT(*)
FROM events
WHERE
  ts >= '2025-01-02' AND ts < '2025-01-03'
GROUP BY
  1
```

`--dialect` picks one of `duckdb`, `postgres`, `bigquery`, `snowflake`, `clickhouse` or `sqlite`; otherwise the
connection's dialect is used. `-o PATH` writes the fixed SQL to a file when there are changes and still prints the
list.

## `--verify`

`--verify` runs the original and each rewrite on small generated tables full of the data that breaks rewrites
(NULLs, duplicates, date boundaries, `infinity`, daylight-saving jumps) in a private in-memory DuckDB, and shows
the rows when they disagree, shrunk to a reproducible case. `--cases N` (default 200), `--seed` and `--timezone`
control the generated data. A test is not a proof, so labels never move up; a counterexample against a `same`
rewrite drops that change and says so. Details: [docs/features/verify.md](verify.md).

## Limits

`same` is kept narrow. No rewrite on text columns, `TIMESTAMP WITH TIME ZONE`, intervals, `TRY_` or
`BETWEEN SYMMETRIC` variants, filters with a time-zone or format argument, or periods past year 9999. A column
counts as typed only when it clearly comes from one table with metadata, not from a CTE or subquery that could
redefine it. It will not guess a partition range (GV004) or a join key (GV003); those stay in `remaining`.
`--write` applies only same-rows rewrites; `--check` exits 2 when one exists.
