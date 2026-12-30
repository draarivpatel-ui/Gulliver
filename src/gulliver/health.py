"""Postgres health: what is wrong in the database itself, as findings with a fix a human can review.

Everything is read from catalogs and statistics views in the read-only session: no table is scanned, nothing is
changed, and the SQL in `fix` is text. Query texts of other sessions are never returned: they can hold personal data.

A check that may not run (no permission, an older server) is listed in `not_checked`, so silence is never mistaken for
health.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .config import ConfigError, Settings
from .core import _engine, _error, _fmt_bytes
from .engines.base import Engine, EngineError

RULES = {
    "GH001": "invalid-index",
    "GH002": "duplicate-index",
    "GH003": "unused-index",
    "GH004": "foreign-key-without-index",
    "GH005": "connections-near-limit",
    "GH006": "long-transaction",
    "GH007": "transaction-id-wraparound",
    "GH008": "dead-rows",
    "GH009": "never-analyzed",
    "GH010": "sequence-near-limit",
    "GH011": "low-cache-hit-rate",
    "GH012": "replication-lag",
    "GH013": "constraint-not-validated",
    "GH014": "table-without-primary-key",
    "GH015": "autovacuum-off",
    "GH016": "blocked-sessions",
}
MB = 1024 * 1024
INT4_MAX = 2_147_483_647
XID_LIMIT = 2_147_483_647
_USER = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%%'"

Run = Callable[..., list[tuple]]


def _f(rule: str, severity: str, obj: str, message: str, fix: str) -> dict[str, Any]:
    return {"rule": rule, "name": RULES[rule], "severity": severity, "object": obj, "message": message, "fix": fix}


def _invalid_indexes(run: Run) -> list[dict[str, Any]]:
    rows = run(f"""SELECT i.indexrelid::regclass::text, i.indrelid::regclass::text, pg_relation_size(i.indexrelid)
        FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE NOT i.indisvalid AND c.relkind = 'i' AND {_USER}
          AND NOT EXISTS (SELECT 1 FROM pg_stat_progress_create_index p WHERE p.index_relid = i.indexrelid)
        ORDER BY 1""")
    return [_f("GH001", "error", idx, f"Index {idx} on {table} is invalid (a CREATE INDEX CONCURRENTLY failed): every "
               f"write still pays for it ({_fmt_bytes(size)}), no query uses it.",
               f"DROP INDEX CONCURRENTLY {idx}; and create it again, or REINDEX INDEX CONCURRENTLY {idx};")
            for idx, table, size in rows]


def _duplicate_indexes(run: Run) -> list[dict[str, Any]]:
    # `a` can go when `b` starts with the same columns in the same order; equal indexes are reported once.
    rows = run(f"""WITH x AS (
          SELECT i.indexrelid AS oid, i.indrelid, i.indexrelid::regclass::text AS name, i.indrelid::regclass::text AS tbl,
                 i.indisunique, i.indisprimary, i.indisreplident, c.relam, i.indnkeyatts, i.indnatts,
                 (i.indkey::int2[])[0:i.indnkeyatts - 1] AS cols, i.indkey::text AS allcols,
                 (i.indclass::oid[])[0:i.indnkeyatts - 1] AS cls, (i.indcollation::oid[])[0:i.indnkeyatts - 1] AS coll,
                 (i.indoption::int2[])[0:i.indnkeyatts - 1] AS opt,
                 coalesce(pg_get_expr(i.indpred, i.indrelid), '') AS pred, i.indexprs IS NOT NULL AS has_expr,
                 pg_get_expr(i.indexprs, i.indrelid) AS exprs, pg_relation_size(i.indexrelid) AS size,
                 EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid) AS constrained
          FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
          WHERE i.indisvalid AND c.relkind = 'i' AND NOT c.relispartition AND {_USER})
        SELECT a.name, a.tbl, b.name, a.size, a.indnkeyatts = b.indnkeyatts AND a.allcols = b.allcols
        FROM x a JOIN x b ON a.indrelid = b.indrelid AND a.oid <> b.oid AND a.relam = b.relam AND a.pred = b.pred
        JOIN pg_am am ON am.oid = a.relam
        WHERE NOT a.constrained AND NOT a.indisprimary AND NOT a.indisreplident
          AND ((a.allcols = b.allcols AND a.exprs IS NOT DISTINCT FROM b.exprs AND a.indnkeyatts = b.indnkeyatts
                AND a.cls = b.cls AND a.coll = b.coll AND a.opt = b.opt AND (NOT a.indisunique OR b.indisunique)
                AND (b.constrained OR (b.indisunique AND NOT a.indisunique) OR a.oid > b.oid))
            OR (am.amname = 'btree' AND NOT a.indisunique AND NOT a.has_expr AND NOT b.has_expr
                AND a.indnatts = a.indnkeyatts AND a.indnkeyatts < b.indnkeyatts
                AND a.cols = b.cols[1:a.indnkeyatts] AND a.cls = b.cls[1:a.indnkeyatts]
                AND a.coll = b.coll[1:a.indnkeyatts] AND a.opt = b.opt[1:a.indnkeyatts]))
        ORDER BY a.size DESC, a.name, b.name""")
    out, seen = [], set()
    for name, table, other, size, same in rows:
        if name in seen:
            continue
        seen.add(name)
        why = f"is the same as {other}" if same else f"is covered by {other}, which starts with the same columns"
        out.append(_f("GH002", "warn", name, f"Index {name} on {table} {why}: {_fmt_bytes(size)} that every write "
                      "keeps up to date for nothing.", f"DROP INDEX CONCURRENTLY {name};"))
    return out


def _unused_indexes(run: Run) -> list[dict[str, Any]]:
    days = run("SELECT extract(epoch FROM now() - coalesce(stats_reset, pg_postmaster_start_time())) / 86400 "
               "FROM pg_stat_database WHERE datname = current_database()")
    age = float(days[0][0]) if days and days[0][0] is not None else 0.0
    rows = run(f"""SELECT i.indexrelid::regclass::text, i.indrelid::regclass::text, pg_relation_size(i.indexrelid)
        FROM pg_stat_user_indexes s JOIN pg_index i ON i.indexrelid = s.indexrelid
        JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE s.idx_scan = 0 AND NOT i.indisunique AND NOT i.indisprimary AND NOT i.indisreplident AND i.indisvalid
          AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid)
          AND pg_relation_size(i.indexrelid) >= {MB} AND {_USER}
        ORDER BY 3 DESC LIMIT 200""")
    enough = age >= 14
    seen = f"in the {age:.0f} days since the statistics started"
    return [_f("GH003", "warn" if enough else "info", idx, f"Index {idx} on {table} ({_fmt_bytes(size)}) was not used "
               f"{seen}." + ("" if enough else " That is too short to be sure."),
               f"Check replicas and monthly jobs first (they keep their own counts), then DROP INDEX CONCURRENTLY {idx};")
            for idx, table, size in rows]


def _foreign_keys(run: Run) -> list[dict[str, Any]]:
    rows = run(f"""SELECT c.conname, c.conrelid::regclass::text, c.confrelid::regclass::text,
            (SELECT string_agg(quote_ident(a.attname), ', ' ORDER BY k.i) FROM unnest(c.conkey) WITH ORDINALITY k(n, i)
             JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.n), t.reltuples::bigint
        FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE c.contype = 'f' AND c.conparentid = 0 AND t.reltuples >= 1000 AND {_USER}
          AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.conrelid AND i.indisvalid AND i.indpred IS NULL
              AND (i.indkey::int2[])[0:cardinality(c.conkey) - 1] @> c.conkey
              AND (i.indkey::int2[])[0:cardinality(c.conkey) - 1] <@ c.conkey)
        ORDER BY t.reltuples DESC LIMIT 200""")
    return [_f("GH004", "warn" if n >= 100_000 else "info", f"{table}.{name}",
               f"{table} ({n:,} rows) has no index on its foreign key ({cols}): each DELETE or key change in {target} "
               "reads the whole table, and joins to it cannot use an index.",
               f"CREATE INDEX CONCURRENTLY ON {table} ({cols});") for name, table, target, cols, n in rows]


def _connections(run: Run) -> list[dict[str, Any]]:
    used, limit, idle = run("""SELECT count(*), current_setting('max_connections')::int
            - coalesce(current_setting('superuser_reserved_connections')::int, 0),
            count(*) FILTER (WHERE state = 'idle') FROM pg_stat_activity WHERE backend_type = 'client backend'""")[0]
    share = used / max(1, limit)
    if share < 0.8:
        return []
    return [_f("GH005", "error" if share >= 0.95 else "warn", "max_connections",
               f"{used} of {limit} connections are in use ({share:.0%}), {idle} of them idle. When they run out, new "
               "clients are refused.", "Use a connection pooler (PgBouncer) or smaller application pools, before "
               "raising max_connections.")]


def _transactions(run: Run) -> list[dict[str, Any]]:
    rows = run("""SELECT pid, state, extract(epoch FROM now() - xact_start)::bigint,
            extract(epoch FROM now() - state_change)::bigint, coalesce(application_name, '')
        FROM pg_stat_activity WHERE backend_type = 'client backend' AND pid <> pg_backend_pid() AND xact_start IS NOT NULL
          AND ((state LIKE 'idle in transaction%%' AND now() - state_change > interval '5 minutes')
               OR now() - xact_start > interval '1 hour') ORDER BY xact_start LIMIT 50""")
    out = []
    for pid, state, age, idle, _app in rows:
        waiting = str(state).startswith("idle in transaction")
        out.append(_f("GH006", "warn", f"pid {pid}", f"Session {pid} has had a transaction open for {age // 60} minutes" +
                      (f" and has done nothing for {idle // 60} of them" if waiting else "") +
                      ": it holds its locks, and vacuum cannot clean up rows that were deleted since.",
                      "Commit in the application" + (", or set idle_in_transaction_session_timeout." if waiting else
                                                     ", or split the job into smaller transactions.")))
    return out


def _wraparound(run: Run) -> list[dict[str, Any]]:
    age, freeze = run("SELECT age(datfrozenxid)::bigint, current_setting('autovacuum_freeze_max_age')::bigint "
                      "FROM pg_database WHERE datname = current_database()")[0]
    share = age / XID_LIMIT
    if share < 0.4 and age < 3 * freeze:
        return []
    worst = run("""SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'm', 't') ORDER BY age(c.relfrozenxid) DESC LIMIT 3""")
    names = ", ".join(r[0] for r in worst)
    return [_f("GH007", "error" if share >= 0.7 else "warn", "database",
               f"The oldest transaction id is {age:,} transactions old ({share:.0%} of the limit). At the limit Postgres "
               f"refuses writes. Oldest tables: {names}.",
               "Find what holds vacuum back (GH006, GH012), then run VACUUM (FREEZE) on those tables.")]


def _dead_rows(run: Run) -> list[dict[str, Any]]:
    rows = run("""SELECT relid::regclass::text, n_live_tup, n_dead_tup, greatest(last_vacuum, last_autovacuum)::text
        FROM pg_stat_user_tables WHERE n_dead_tup >= 10000 AND n_dead_tup > 0.2 * (n_live_tup + n_dead_tup)
        ORDER BY n_dead_tup DESC LIMIT 100""")
    return [_f("GH008", "warn", table, f"{table} has {dead:,} dead rows next to {live:,} live ones "
               f"({dead / (live + dead):.0%}); last vacuum: {last or 'never'}. Every scan reads them too.",
               f"VACUUM (ANALYZE) {table}; and when it comes back: ALTER TABLE {table} SET "
               "(autovacuum_vacuum_scale_factor = 0.02);") for table, live, dead, last in rows]


def _never_analyzed(run: Run) -> list[dict[str, Any]]:
    rows = run(f"""SELECT s.relid::regclass::text, pg_relation_size(s.relid) FROM pg_stat_user_tables s
        JOIN pg_class c ON c.oid = s.relid WHERE s.last_analyze IS NULL AND s.last_autoanalyze IS NULL
          AND c.relkind = 'r' AND pg_relation_size(s.relid) >= {MB}
          AND NOT EXISTS (SELECT 1 FROM pg_statistic st WHERE st.starelid = s.relid)
        ORDER BY 2 DESC LIMIT 100""")
    return [_f("GH009", "warn", table, f"{table} ({_fmt_bytes(size)}) has no planner statistics: Postgres guesses its "
               "row counts, and so do Gulliver's estimates.", f"ANALYZE {table};") for table, size in rows]


def _sequences(run: Run) -> list[dict[str, Any]]:
    rows = run("""SELECT s.seqrelid::regclass::text, pg_sequence_last_value(s.seqrelid), s.seqmax,
            d.refobjid::regclass::text, a.attname::text, format_type(a.atttypid, NULL)
        FROM pg_sequence s LEFT JOIN pg_depend d ON d.objid = s.seqrelid AND d.classid = 'pg_class'::regclass
             AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i') AND d.refobjsubid > 0
        LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
        WHERE s.seqincrement > 0 AND NOT s.seqcycle AND has_sequence_privilege(s.seqrelid, 'SELECT, USAGE')""")
    out = []
    for seq, last, top, table, column, kind in rows:
        limit = min(int(top), {"integer": INT4_MAX, "smallint": 32_767}.get(kind or "", int(top)))
        if last is None or last / limit < 0.75:
            continue
        where = f"{table}.{column} ({kind})" if table else seq
        out.append(_f("GH010", "error" if last / limit >= 0.9 else "warn", seq,
                      f"{where} is at {last:,} of {limit:,} ({last / limit:.0%}). At the limit every INSERT fails.",
                      f"Move {table}.{column} to bigint (this rewrites the table: plan it, and check the migration with "
                      "gulliver lint --migrations)." if table else f"ALTER SEQUENCE {seq} AS bigint;"))
    return out


def _cache(run: Run) -> list[dict[str, Any]]:
    hit, read = run("SELECT coalesce(sum(heap_blks_hit), 0)::bigint, coalesce(sum(heap_blks_read), 0)::bigint "
                    "FROM pg_statio_user_tables")[0]
    if read < 100_000 or hit / (hit + read) >= 0.9:
        return []
    return [_f("GH011", "info", "shared_buffers", f"{hit / (hit + read):.0%} of table reads came from Postgres' own "
               "cache (the operating system may cache the rest). Large scans push other data out.",
               "Find the scans with gulliver top; raise shared_buffers when they are needed.")]


def _replication(run: Run) -> list[dict[str, Any]]:
    out = []
    if run("SELECT pg_is_in_recovery()")[0][0]:
        behind = run("SELECT extract(epoch FROM now() - pg_last_xact_replay_timestamp())::bigint "
                     "WHERE pg_last_wal_receive_lsn() IS DISTINCT FROM pg_last_wal_replay_lsn()")
        if behind and behind[0][0] is not None and behind[0][0] > 60:
            out.append(_f("GH012", "warn", "this replica", f"This replica is {behind[0][0]} seconds behind, so answers "
                          "read here are old.", "Look for long queries on the replica, or read from the primary."))
        return out
    for name, state, lag in run("""SELECT coalesce(application_name, client_addr::text, 'replica'), state,
            pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)::bigint FROM pg_stat_replication"""):
        if lag is not None and lag > 100 * MB:
            out.append(_f("GH012", "warn", str(name), f"Replica {name} ({state}) is {_fmt_bytes(lag)} behind.",
                          "Check its disk, network and long queries."))
    for slot, kept in run("""SELECT slot_name::text, pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)::bigint
            FROM pg_replication_slots WHERE NOT active"""):
        if kept is not None and kept > 1024 * MB:
            out.append(_f("GH012", "error", slot, f"Nobody reads replication slot {slot}, and it keeps {_fmt_bytes(kept)} "
                          "of write-ahead log. That grows until the disk is full.",
                          f"Reconnect its consumer, or drop it: SELECT pg_drop_replication_slot('{slot}');"))
    return out


def _constraints(run: Run) -> list[dict[str, Any]]:
    rows = run(f"""SELECT c.conname, c.conrelid::regclass::text FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace WHERE NOT c.convalidated AND c.conparentid = 0 AND {_USER}
        ORDER BY 2, 1 LIMIT 100""")
    return [_f("GH013", "info", f"{table}.{name}", f"Constraint {name} on {table} was added NOT VALID and never checked: "
               "older rows may break it.", f'ALTER TABLE {table} VALIDATE CONSTRAINT "{name}";') for name, table in rows]


def _no_primary_key(run: Run) -> list[dict[str, Any]]:
    rows = run(f"""SELECT c.oid::regclass::text, c.reltuples::bigint FROM pg_class c JOIN pg_namespace n
          ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND c.reltuples >= 10000
          AND {_USER} AND NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = c.oid AND i.indisunique)
        ORDER BY 2 DESC LIMIT 100""")
    return [_f("GH014", "info", table, f"{table} ({n:,} rows) has no primary key or unique index: duplicates go unseen, "
               "and gulliver diff has no key to compare on.", "Add a primary key; gulliver check --unique COLUMN shows "
               "whether a column can be one.") for table, n in rows]


def _autovacuum_off(run: Run) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    server = run("SELECT setting FROM pg_settings WHERE name = 'autovacuum'")
    if server and server[0][0] == "off":
        out.append(_f("GH015", "error", "server", "Autovacuum is off for the whole server: dead rows pile up and "
                      "transaction ids can wrap around.", "ALTER SYSTEM SET autovacuum = 'on'; SELECT pg_reload_conf();"))
    rows = run(f"""SELECT c.oid::regclass::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'm') AND {_USER}
          AND EXISTS (SELECT 1 FROM unnest(c.reloptions) o
                      WHERE o IN ('autovacuum_enabled=false', 'autovacuum_enabled=off', 'autovacuum_enabled=0'))
        ORDER BY 1 LIMIT 100""")
    return out + [_f("GH015", "warn", table, f"Autovacuum is switched off for {table}: dead rows pile up and the "
                     "table gets slower.", f"ALTER TABLE {table} RESET (autovacuum_enabled);") for (table,) in rows]


def _blocked_sessions(run: Run) -> list[dict[str, Any]]:
    rows = run("""SELECT b.pid, b.state, extract(epoch FROM now() - b.query_start)::bigint, count(*)
        FROM pg_stat_activity a CROSS JOIN LATERAL unnest(pg_blocking_pids(a.pid)) AS bp(pid)
        JOIN pg_stat_activity b ON b.pid = bp.pid
        GROUP BY b.pid, b.state, b.query_start ORDER BY count(*) DESC LIMIT 20""")
    return [_f("GH016", "warn", f"pid {pid}",
               f"Session {pid} ({state or 'unknown state'}, last statement {secs or 0}s ago) holds a lock that {waiting} "
               "other session(s) wait for.",
               # cancel only stops a statement that runs; an idle session keeps its locks until it ends
               f"SELECT pg_{'terminate' if str(state).startswith('idle') else 'cancel'}_backend({pid});")
            for pid, state, secs, waiting in rows]


CHECKS: dict[str, Callable[[Run], list[dict[str, Any]]]] = {
    "invalid_indexes": _invalid_indexes, "duplicate_indexes": _duplicate_indexes, "unused_indexes": _unused_indexes,
    "foreign_keys": _foreign_keys, "connections": _connections, "transactions": _transactions,
    "wraparound": _wraparound, "dead_rows": _dead_rows, "statistics": _never_analyzed, "sequences": _sequences,
    "cache": _cache, "replication": _replication, "constraints": _constraints, "primary_keys": _no_primary_key,
    "autovacuum": _autovacuum_off, "blocked_sessions": _blocked_sessions,
}
_ORDER = {"error": 0, "warn": 1, "info": 2}


def health(settings: Settings, connection: str | None = None, checks: list[str] | None = None,
           limit: int = 25) -> dict[str, Any]:
    """Run the checks. status: fail (an error finding), warn or ok."""
    unknown = [c for c in checks or [] if c not in CHECKS]
    if unknown:
        return _error(f"Unknown check(s): {', '.join(unknown)}.", f"Use one or more of: {', '.join(CHECKS)}.")
    if not 1 <= limit <= 200:
        return _error("--limit must be between 1 and 200.", "Use a limit from 1 to 200, for example --limit 25.")
    try:
        with _engine(settings, connection) as (conn, engine):
            if engine.name != "postgres":
                return _error(f"Health checks read Postgres' own statistics; connection '{conn.name}' is {engine.name}.",
                              "Use a Postgres connection. For data quality on any engine, use gulliver_check.")
            findings, not_checked, done = _run_checks(engine, checks or list(CHECKS))
    except (EngineError, ConfigError) as exc:
        return _error(str(exc))
    findings.sort(key=lambda f: _ORDER[f["severity"]])
    counts = {s: sum(f["severity"] == s for f in findings) for s in _ORDER}
    status = "fail" if counts["error"] else "warn" if counts["warn"] else "ok"
    out: dict[str, Any] = {"status": status, "connection": conn.name, "engine": engine.name, "counts": counts,
                           "findings": findings[:limit], "checked": done}
    if len(findings) > limit:
        out["findings_omitted"] = len(findings) - limit
    if not_checked:
        out["not_checked"] = not_checked
    out["next_step"] = ("Show the human the findings and their fix. Gulliver does not run the fixes: they change the "
                        "database." if findings else
                        "Some checks could not run, see not_checked." if not_checked else "Nothing to fix.")
    return out


def _run_checks(engine: Engine, names: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[str]]:
    findings: list[dict[str, Any]] = []
    not_checked: list[dict[str, str]] = []
    done: list[str] = []

    def run(sql: str) -> list[tuple]:
        return engine._run(sql.replace("%%", "%"))  # type: ignore[attr-defined]  # Postgres only

    for name in names:
        try:
            findings += CHECKS[name](run)
            done.append(name)
        except EngineError as exc:
            not_checked.append({"check": name, "reason": str(exc)})
    twice = {f["object"] for f in findings if f["rule"] == "GH002"}     # one finding per index is enough
    findings = [f for f in findings if f["rule"] != "GH003" or f["object"] not in twice]
    return findings, not_checked, done


def render_text(result: dict[str, Any]) -> str:
    if result.get("status") == "error":
        return f"error: {result['error']}\nnext: {result['next_step']}"
    lines = [f"Postgres health on '{result['connection']}': {result['status']}"]
    for f in result["findings"]:
        lines += [f"{f['severity']:5} {f['rule']} {f['name']}: {f['message']}", f"      fix: {f['fix']}"]
    if result.get("findings_omitted"):
        lines.append(f"... and {result['findings_omitted']} more (--limit)")
    for item in result.get("not_checked") or []:
        lines.append(f"not checked: {item['check']}: {item['reason']}")
    lines.append(f"\nnext: {result['next_step']}")
    return "\n".join(lines)
