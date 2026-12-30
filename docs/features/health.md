# Postgres health: `gulliver health`

What is wrong in the database itself, as findings with a fix a human can review.

```bash
gulliver health -c prod
gulliver health -c prod --checks duplicate_indexes,foreign_keys --limit 50 --json
```

MCP: `gulliver_health` (with the default tool list: `gulliver_more` with `tool: "health"`).

Everything is read from Postgres' catalogs and statistics views in the read-only session. No table is scanned and
nothing is changed: `fix` is text for the human. Query texts of other sessions are never returned, because they can
hold personal data. A check that could not run (no permission, an older server) is listed in `not_checked`.

| Rule | Check (`--checks`) | Finds |
|---|---|---|
| GH001 | `invalid_indexes` | indexes left invalid by a failed `CREATE INDEX CONCURRENTLY` |
| GH002 | `duplicate_indexes` | an index that equals another one, or is the start of a longer one |
| GH003 | `unused_indexes` | indexes of 1 MB or more that no query used since the statistics started (`info` when that is under 14 days) |
| GH004 | `foreign_keys` | foreign keys without an index on tables of 1,000 rows or more |
| GH005 | `connections` | 80% or more of the connections in use |
| GH006 | `transactions` | sessions idle in a transaction for 5 minutes, or a transaction open for an hour |
| GH007 | `wraparound` | transaction ids getting old, before Postgres refuses writes |
| GH008 | `dead_rows` | tables with 10,000 or more dead rows that are over 20% of the table |
| GH009 | `statistics` | tables without planner statistics, which also makes Gulliver's estimates poor |
| GH010 | `sequences` | sequences at 75% or more of their limit, or of the integer column they fill |
| GH011 | `cache` | under 90% of table reads from Postgres' own cache |
| GH012 | `replication` | replicas that lag, and slots nobody reads that keep the write-ahead log |
| GH013 | `constraints` | constraints added `NOT VALID` and never validated |
| GH014 | `primary_keys` | tables of 10,000 rows or more without a primary key or unique index |
| GH015 | `autovacuum` | tables with autovacuum switched off, or the whole server |
| GH016 | `blocked_sessions` | sessions waiting for a lock, with the session that holds it |

`status` is `fail` when a finding has severity `error`, `warn` when one has `warn`, and `ok` otherwise. The CLI exits
with 4 on `fail`.

## Limits

- Postgres only. Counts come from the server you connect to: a replica keeps its own index usage.
- Row counts are the planner's estimates.
- GH003 cannot see that an index is needed once a year. Ask before dropping one.
