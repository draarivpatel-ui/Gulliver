# `gulliver diff`: prove two queries return the same rows

**The problem.** You refactor a model, change a migration or switch to an incremental build. You need evidence
that the new query returns the same rows as the old one, at a size where pulling both sides into one place is not
possible.

```bash
gulliver diff --left "select * from fct_orders" --right "select * from fct_orders_v2" --key order_id
gulliver diff --left orders --right orders --key id -c postgres_prod --right-connection snowflake_new
gulliver diff --left orders --right orders --key id --values 5 --profile
```

MCP: `gulliver_diff` (arguments `left`, `right`, `key`, `connection`, `right_connection`, `columns`, `values`,
`profile`).

## How it works

Each side is reduced inside its engine to 256 buckets of (row count, sum of MD5 row hashes) keyed by a hash of
the key columns. Only buckets that differ are opened, with a finer second pass when they are big, to list keys that
are missing, extra or changed and which columns differ. That costs about one scan per side and scales to billions
of rows. The hash is MD5 on every engine, so one side can be on DuckDB and the other on BigQuery or Snowflake.

Rows are compared by `--key`: one column, or a comma list for a composite key. Key parts join with `|`, escaping
`~` as `~~` and embedded `|` as `~p`; parts without those characters are unchanged. The key columns are always
compared. `--columns a,b` limits the other columns compared.

## Example (demo database)

```bash
gulliver demo demo.duckdb --events 100000
gulliver diff --left "select * from events" --right "select * from events" --key event_id --dsn demo.duckdb
```

```text
## Data diff

- Left `default`: 100,000 rows
- Right `default`: 100,000 rows
- Key: event_id; columns compared: amount, event_id, event_type, ts, user_id
- Identical: yes

**Next step:** Identical: same keys and same values in the compared columns.
```

## Values and profiles

`--values N` (0-20) fetches the left and right values of the differing columns for up to N changed keys (at most
20 columns), as text. `--profile` compares a column profile of both sides: row count, and per column the null
share (more than 0.5 points apart), distinct count (more than 1% apart), min, max and top values. Both run as extra
gated queries, and the values pass the result guard, so masked columns stay masked. A profile is a summary to read
before the row-by-row result, not a proof.

## NULLs, floats and time zones

Values are compared as text in the engine. A NULL is not the same text as `''`, and two engines may format the same
number or timestamp differently (for example `1.0` against `1.000`, or a time zone offset). Cast or round those
columns in the queries before you compare. Both queries are priced first; over budget the call returns `block` and
nothing runs, and the result has a `receipt_id`.

## Limits

- The evidence is the hash of the compared columns; a hash collision is not expected, but this is not a formal
  proof.
- The key must identify a row. Duplicate keys on one side show up as a changed bucket, not as unique rows.
- The two sides must use the same column names in the same order for the compared columns.
- Details of the profile comparison also appear in [docs/features/profile.md](profile.md).
