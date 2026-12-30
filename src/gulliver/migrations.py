"""Migration lint: DDL that locks, rewrites or breaks (rules GM001+).

Scale lint (GV...) looks at reads. A migration is the opposite: a few short statements that can block every
writer of a big table, rewrite it, or break the readers. These rules look at the statements scale lint skips
as "not a read":

  GM001  add-not-null-without-default   ADD COLUMN ... NOT NULL without DEFAULT fails on a table with rows
  GM002  index-not-concurrent           CREATE / DROP INDEX without CONCURRENTLY blocks writes (Postgres)
  GM003  drop-column                    readers of the column break; the data is gone
  GM004  drop-table                     readers break; the data is gone
  GM005  column-type-change             rewrites the table under an exclusive lock, and may fail on old values
  GM006  not-idempotent                 no IF EXISTS / IF NOT EXISTS: a second run of the migration fails
  GM007  set-not-null                   scans the whole table under an exclusive lock (Postgres)
  GM008  constraint-validates-under-lock  FOREIGN KEY / CHECK without NOT VALID, UNIQUE / PRIMARY KEY that
                                        builds its index inside ALTER TABLE (Postgres)
  GM009  rename                         readers that use the old name break
  GM010  long-transaction               several locking statements, or DDL plus a backfill, in one transaction
  GM011  concurrently-in-transaction    CREATE / DROP INDEX CONCURRENTLY cannot run inside a transaction
  GM012  full-table-write               UPDATE / DELETE without WHERE, or TRUNCATE
  GM013  blocking-maintenance           VACUUM FULL, CLUSTER, REINDEX without CONCURRENTLY (Postgres)
  GM014  volatile-default               a new column whose default differs per row rewrites the table (Postgres)
  GM015  explicit-table-lock            LOCK TABLE stops the other sessions (Postgres)
  GM016  blocking-view-refresh          REFRESH MATERIALIZED VIEW without CONCURRENTLY blocks readers (Postgres)
  GM017  disabled-triggers              DISABLE TRIGGER, session_replication_role = replica (Postgres)
  GM018  risky-column-type              money, char(n), timestamp without time zone (Postgres)
  GM019  small-primary-key              an int or serial primary key runs out of numbers
  GM020  replace-table                  CREATE OR REPLACE TABLE drops the old table and its rows
  GM021  grant-to-public                GRANT ... TO PUBLIC gives every user the rights, now and later
  GM022  logged-switch-rewrite          SET LOGGED / SET UNLOGGED rewrites the table (Postgres)
  GM023  drop-constraint                a key or check that kept the data right is gone
  GM024  missing-lock-timeout           ALTER TABLE without SET lock_timeout first (Postgres)

A table the same migration creates is new and empty, so nothing on it locks or breaks anyone: the lock and
NOT NULL rules skip it. With table sizes (a connection's catalog metadata, free) the lock rules become errors
on big tables, info on small ones, and the findings are ranked by table size.

Off by default in `gulliver lint`: use `--migrations`, `[lint] migrations = "on"`, or a file that looks like a
migration (see `is_migration_path`; then nothing is reported above `warn`, so a lint run that passed still
passes). It never runs anything.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .identifiers import TableRef

RULES = {
    "GM001": "add-not-null-without-default",
    "GM002": "index-not-concurrent",
    "GM003": "drop-column",
    "GM004": "drop-table",
    "GM005": "column-type-change",
    "GM006": "not-idempotent",
    "GM007": "set-not-null",
    "GM008": "constraint-validates-under-lock",
    "GM009": "rename",
    "GM010": "long-transaction",
    "GM011": "concurrently-in-transaction",
    "GM012": "full-table-write",
    "GM013": "blocking-maintenance",
    "GM014": "volatile-default",
    "GM015": "explicit-table-lock",
    "GM016": "blocking-view-refresh",
    "GM017": "disabled-triggers",
    "GM018": "risky-column-type",
    "GM019": "small-primary-key",
    "GM020": "replace-table",
    "GM021": "grant-to-public",
    "GM022": "logged-switch-rewrite",
    "GM023": "drop-constraint",
    "GM024": "missing-lock-timeout",
}
# id -> (default severity, what it means, how to fix)
RULE_DOCS: dict[str, tuple[str, str, str]] = {
    "GM001": ("error", "ADD COLUMN ... NOT NULL without a DEFAULT fails as soon as the table has rows.",
              "Add the column nullable (or with a DEFAULT), backfill it in batches, then set NOT NULL."),
    "GM002": ("warn", "CREATE INDEX / DROP INDEX without CONCURRENTLY blocks every write to the table until it "
                      "is done (Postgres).",
              "Use CREATE INDEX CONCURRENTLY / DROP INDEX CONCURRENTLY, outside a transaction."),
    "GM003": ("warn", "Dropping a column breaks every query, view and model that still reads it, and the data "
                      "is gone.",
              "Check the readers first (gulliver_impact table.column), stop writing the column, then drop it "
              "in a later release."),
    "GM004": ("warn", "Dropping a table (or schema) breaks every reader, and the data is gone.",
              "Check the readers first (gulliver_impact table); rename or archive before you drop."),
    "GM005": ("warn", "Changing a column's type rewrites the whole table under an exclusive lock on most "
                      "engines, and fails when an old value does not fit the new type.",
              "Add a new column with the new type, backfill it in batches, switch the readers, then drop the "
              "old column."),
    "GM006": ("info", "Without IF EXISTS / IF NOT EXISTS the statement fails when the migration runs a second "
                      "time (a retry after a half-applied run).",
              "Add IF EXISTS to DROP and IF NOT EXISTS to CREATE / ADD COLUMN."),
    "GM007": ("warn", "SET NOT NULL scans the whole table while it holds an exclusive lock (Postgres).",
              "Add CHECK (col IS NOT NULL) NOT VALID, VALIDATE CONSTRAINT it, then SET NOT NULL (Postgres 12+ "
              "skips the scan when a valid check exists)."),
    "GM008": ("warn", "Adding a FOREIGN KEY or CHECK without NOT VALID checks every row under a lock; adding "
                      "UNIQUE or PRIMARY KEY builds its index inside ALTER TABLE, blocking writes (Postgres).",
              "FOREIGN KEY / CHECK: add it NOT VALID, then VALIDATE CONSTRAINT in a second statement. UNIQUE / "
              "PRIMARY KEY: CREATE UNIQUE INDEX CONCURRENTLY first, then ADD CONSTRAINT ... USING INDEX."),
    "GM009": ("warn", "Renaming a table or column breaks every reader that still uses the old name.",
              "Add the new name next to the old one (a new column, or a view with the old name), move the "
              "readers, then remove the old name."),
    "GM010": ("warn", "One transaction takes locks on several existing tables, or mixes DDL with a data "
                      "backfill: every lock is held until COMMIT.",
              "Split the migration: one short transaction per table, and backfill data outside the DDL "
              "transaction, in batches."),
    "GM011": ("error", "CREATE INDEX CONCURRENTLY and DROP INDEX CONCURRENTLY cannot run inside a transaction "
                       "block (Postgres): the migration fails.",
              "Move the statement out of BEGIN ... COMMIT (most migration tools have a no-transaction mode)."),
    "GM012": ("warn", "UPDATE or DELETE without WHERE (or TRUNCATE) touches every row in one statement: a long "
                      "lock, a long transaction and a lot of write-ahead log.",
              "Backfill in batches with a WHERE on the key, or confirm the table is small."),
    "GM013": ("error", "VACUUM FULL and CLUSTER rewrite a table while every reader and writer waits; REINDEX "
                       "blocks writes (Postgres).",
              "REINDEX: use REINDEX ... CONCURRENTLY (Postgres 12+). VACUUM FULL / CLUSTER: use a plain VACUUM, "
              "or the pg_repack extension."),
    "GM014": ("warn", "A new column with a volatile DEFAULT (or a serial type) differs per row, so Postgres rewrites "
                      "the whole table under an exclusive lock.",
              "Add the column without a default, set the default for new rows, then fill old rows in batches."),
    "GM015": ("warn", "LOCK TABLE stops other sessions until the transaction ends; without a mode Postgres "
                      "takes the heaviest lock, ACCESS EXCLUSIVE (Postgres).",
              "Let the statement that needs a lock take it itself, and set lock_timeout first."),
    "GM016": ("warn", "REFRESH MATERIALIZED VIEW without CONCURRENTLY locks the view, so every reader waits "
                      "until the refresh is done (Postgres).",
              "Use REFRESH MATERIALIZED VIEW CONCURRENTLY (it needs a unique index on the view)."),
    "GM017": ("error", "DISABLE TRIGGER ALL switches off foreign keys until they are enabled again, and "
                       "session_replication_role = replica does the same for the whole session (Postgres).",
              "Load rows in the right order, or make the constraint DEFERRABLE."),
    "GM018": ("info", "money depends on a server setting, char(n) pads with spaces, and timestamp without time "
                      "zone forgets the time zone.",
              "Use numeric, text, and timestamptz instead."),
    "GM019": ("info", "An int or serial primary key runs out at 2,147,483,647 (smallint at 32,767), and changing "
                      "it later rewrites the table.",
              "Use bigint GENERATED ALWAYS AS IDENTITY from the start."),
    "GM020": ("warn", "CREATE OR REPLACE TABLE drops the existing table and its rows before it is recreated in "
                      "one statement.",
              "Write to a new name and swap, or keep a copy of the old rows."),
    "GM021": ("warn", "GRANT ... TO PUBLIC gives every user who can log in the rights in the statement, today "
                      "and in the future.",
              "Create a role for it and grant the rights to that role instead."),
    "GM022": ("warn", "SET UNLOGGED / SET LOGGED rewrites the whole table under an exclusive lock; an unlogged "
                      "table also loses rows after a crash (Postgres).",
              "Create the table with the setting you need; do not switch an existing table."),
    "GM023": ("warn", "Without the constraint the database accepts the rows it kept out: duplicates without a "
                      "primary key, orphans without a foreign key. Logical replication needs the primary key too.",
              "Add the new constraint in the same migration, or make sure nothing relies on the old one."),
    "GM024": ("info", "ALTER TABLE without SET lock_timeout first: a statement that waits for a lock makes every "
                      "new query wait behind it (Postgres).",
              "Put SET lock_timeout = '5s' (or SET LOCAL) before the first statement that locks an existing "
              "table, then try again if it gives up."),
}
SEVERITY_ORDER = {"error": 0, "warn": 1, "info": 2}
# how bad these are depends on the table size
SIZE_RULES = frozenset({"GM002", "GM005", "GM007", "GM008", "GM012", "GM013", "GM014", "GM022"})
NEW_TABLE_SKIPS = frozenset({"GM001", "GM002", "GM003", "GM005", "GM007", "GM008", "GM009", "GM012", "GM013", "GM014",
                             "GM015", "GM016", "GM020", "GM022", "GM023"})
POSTGRES_ONLY = frozenset({"GM002", "GM007", "GM008", "GM011", "GM013", "GM014", "GM015", "GM016", "GM017", "GM018",
                           "GM022", "GM024"})
BIG_TABLE_ROWS = 1_000_000
SMALL_TABLE_ROWS = 10_000
MAX_FINDINGS = 200
MAX_STATEMENTS = 2_000
MODES = ("auto", "on", "off")

_DDL_START = re.compile(r"(?i)(?:ALTER|CREATE|DROP|TRUNCATE)\b")
_COMMENT = re.compile(r"""('(?:[^']|'')*'|"(?:[^"]|"")*")|--[^\n]*|/\*.*?\*/""", re.S)
# commands sqlglot does not model: it gives them back as plain text
_REF = r'(?:"[^"]+"|[\w$]+)(?:\s*\.\s*(?:"[^"]+"|[\w$]+))*'
_VACUUM = re.compile(rf"(?i)VACUUM\s*(?P<options>\([^)]*\)|(?:\s*\b(?:FULL|FREEZE|VERBOSE|ANALYZE)\b)*)\s*(?P<table>{_REF})?")
_CLUSTER = re.compile(rf"(?i)CLUSTER\b\s*(?:\([^)]*\)|VERBOSE\b)?\s*(?P<table>{_REF})?")
_REINDEX = re.compile(rf"(?i)REINDEX\s*(?:\([^)]*\))?\s*(?P<kind>TABLE|INDEX|SCHEMA|DATABASE|SYSTEM)\s+(?P<name>{_REF})")
_REFRESH = re.compile(rf"(?i)REFRESH\s+MATERIALIZED\s+VIEW\s+(?P<table>{_REF})(?P<rest>.*)", re.S)
_LOCK = re.compile(r"(?i)LOCK\s+(?:TABLE\s+)?(?:ONLY\s+)?(?P<tables>.+?)(?:\s+IN\s+(?P<mode>[A-Z ]+?)\s+MODE)?"
                   r"(?:\s+NOWAIT)?\s*;?$", re.S)
_TRIGGER = re.compile(rf"(?i)ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?P<table>{_REF})\s+"
                      rf"(?P<action>DISABLE|ENABLE(?:\s+(?:REPLICA|ALWAYS))?)\s+TRIGGER\s+(?P<trigger>{_REF})\s*;?$")
_GRANT = re.compile(r"(?i)GRANT\s+(?P<rights>.+?)\s+ON\s+(?P<object>.+?)\s+TO\s+(?P<roles>.+)$", re.S)
_WITH_DATA = re.compile(r"(?i)\s+WITH\s+(?:NO\s+)?DATA\s*;?\s*$")  # end of CREATE ... AS; sqlglot reads it for tables only
_LIGHT_LOCKS = frozenset({"ACCESS SHARE", "ROW SHARE", "ROW EXCLUSIVE", "SHARE UPDATE EXCLUSIVE"})
_READ_RIGHTS = frozenset({"SELECT", "USAGE", "CONNECT", "EXECUTE"})
_BIG_INT_DIALECTS = frozenset({"bigquery", "snowflake", "sqlite", "clickhouse"})  # INT is 64 bits, or no serial key
# Flyway V1__init.sql / R__view.sql, numbered 0001_init.sql or 20240101120000_add_x.sql, *.up.sql / *.down.sql
_MIGRATION_FILE = re.compile(r"(?i)(?:[VUR]\d*(?:[._]\d+)*__\w[\w.\- ]*|\d{3,}[_\-]\w[\w.\- ]*|[\w.\- ]+\.(?:up|down))\.sql")
_MIGRATION_DIRS = frozenset({"migrations", "migration", "migrate", "db_migrations", "flyway", "alembic",
                             "liquibase", "changelogs", "schema_migrations"})


def rules() -> list[dict[str, Any]]:
    return [{"rule": rid, "name": name, "default_severity": RULE_DOCS[rid][0], "description": RULE_DOCS[rid][1],
             "fix": RULE_DOCS[rid][2], "autofix": "none"} for rid, name in RULES.items()]


def mode_from(value: Any) -> str:
    """`[lint] migrations`: "auto" (default), "on" or "off"; true and false also work."""
    if value is True:
        return "on"
    if value is False:
        return "off"
    text = str(value).strip().lower()
    if text not in MODES:
        raise ValueError(f"migrations = {value!r}: use \"auto\", \"on\" or \"off\"")
    return text


def is_migration_path(path: str | PurePath) -> bool:
    """True for a .sql file that is named or filed like a migration (a migrations/ folder, V1__x.sql,
    0001_x.sql, x.up.sql). Only the path is looked at."""
    p = PurePath(str(path))
    if p.suffix.lower() != ".sql":
        return False
    if any(part.lower() in _MIGRATION_DIRS for part in p.parts[:-1]):
        return True
    return bool(_MIGRATION_FILE.fullmatch(p.name))


@dataclass
class MigrationFinding:
    rule: str
    severity: str
    message: str
    statement: int                 # 1-based statement number
    table: str | None = None
    table_rows: int | None = None
    table_bytes: int | None = None

    @property
    def name(self) -> str:
        return RULES[self.rule]

    @property
    def fix(self) -> str:
        return RULE_DOCS[self.rule][2]

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"rule": self.rule, "name": self.name, "severity": self.severity,
                               "message": self.message, "fix": self.fix, "statement": self.statement}
        if self.table:
            out["table"] = self.table
        if self.table_rows is not None:
            out["table_rows"] = self.table_rows
        if self.table_bytes is not None:
            out["table_bytes"] = self.table_bytes
        return out


def _name(table: exp.Expression | None) -> str | None:
    if not isinstance(table, exp.Table) or not table.name:
        return None
    return ".".join(p for p in (table.catalog, table.db, table.name) if p).lower()


def _parse(sql: str, dialect: str) -> exp.Expression | None:
    logger = logging.getLogger("sqlglot")
    before = logger.disabled
    logger.disabled = True  # "falling back to Command" is expected for DDL sqlglot does not model
    try:
        return sqlglot.parse_one(sql, read=dialect)
    except (SqlglotError, ValueError, RecursionError):
        return None
    finally:
        logger.disabled = before


def _constraint_kinds(column: exp.ColumnDef) -> list[exp.Expression]:
    return [c.args.get("kind") for c in column.args.get("constraints") or [] if c.args.get("kind") is not None]


def _has_value_for_old_rows(column: exp.ColumnDef) -> bool:
    kinds = _constraint_kinds(column)
    if any(isinstance(k, (exp.DefaultColumnConstraint, exp.GeneratedAsIdentityColumnConstraint,
                          exp.AutoIncrementColumnConstraint, exp.ComputedColumnConstraint)) for k in kinds):
        return True
    dtype = column.args.get("kind")
    return dtype is not None and "SERIAL" in dtype.sql().upper()


def _risky_type(column: exp.ColumnDef, dialect: str) -> str | None:
    """What is wrong with the type of a column, for GM018."""
    dtype = column.args.get("kind")
    why = {exp.DataType.Type.MONEY: "depends on a server setting; use numeric",
           exp.DataType.Type.CHAR: "pads with spaces; use text",
           exp.DataType.Type.TIMESTAMP: "forgets the time zone; use timestamptz"}.get(
        dtype.this if isinstance(dtype, exp.DataType) else None)
    return f"{column.name} is {dtype.sql(dialect=dialect).lower()}, which {why}" if why else None


def _small_key(table: exp.Schema) -> tuple[str, str, str] | None:
    """(column, type, last number) when the primary key is one column of a small whole-number type, for GM019."""
    limits = {exp.DataType.Type.INT: "2,147,483,647", exp.DataType.Type.SERIAL: "2,147,483,647",
              exp.DataType.Type.SMALLINT: "32,767", exp.DataType.Type.SMALLSERIAL: "32,767"}
    columns = {c.name.lower(): c for c in table.expressions if isinstance(c, exp.ColumnDef)}
    keys = [name for name, c in columns.items()
            if any(isinstance(k, exp.PrimaryKeyColumnConstraint) for k in _constraint_kinds(c))]
    for key in table.find_all(exp.PrimaryKey):
        keys += [part.name.lower() for part in key.expressions]
    column = columns.get(keys[0]) if len(keys) == 1 else None
    dtype = column.args.get("kind") if column is not None else None
    if not isinstance(dtype, exp.DataType) or dtype.this not in limits:
        return None
    return column.name, dtype.sql(dialect="postgres").lower(), limits[dtype.this]


def _volatile_default(column: exp.ColumnDef) -> str | None:
    dtype = column.args.get("kind")
    if isinstance(dtype, exp.DataType) and dtype.this in (
            exp.DataType.Type.SERIAL, exp.DataType.Type.BIGSERIAL, exp.DataType.Type.SMALLSERIAL):
        return dtype.sql().lower()
    for kind in _constraint_kinds(column):
        if isinstance(kind, exp.DefaultColumnConstraint) and kind.this is not None:
            expr = kind.this
            if isinstance(expr, exp.Uuid):
                return "gen_random_uuid()"
            if isinstance(expr, exp.Rand):
                return "random()"
            if isinstance(expr, exp.Anonymous) and expr.name.lower() in (
                    "uuid_generate_v4", "clock_timestamp", "nextval"):
                return expr.sql().lower()
    return None


def _is_not_null(column: exp.ColumnDef) -> bool:
    for kind in _constraint_kinds(column):
        if isinstance(kind, exp.PrimaryKeyColumnConstraint):
            return True
        if isinstance(kind, exp.NotNullColumnConstraint) and not kind.args.get("allow_null"):
            return True
    return False


def _statement(tree: exp.Expression, dialect: str, in_tx: bool) -> list[tuple]:
    """(rule, message, table[, severity]) for one parsed statement."""
    out: list[tuple] = []
    if isinstance(tree, exp.Alter) and str(tree.args.get("kind") or "").upper() == "TABLE":
        table = _name(tree.this)
        shown = table or "the table"
        for action in tree.args.get("actions") or []:
            if isinstance(action, exp.ColumnDef):
                col = action.name
                if _is_not_null(action) and not _has_value_for_old_rows(action):
                    out.append(("GM001", f"{shown}: new column {col} is NOT NULL and has no DEFAULT, so the "
                                         "statement fails when the table has rows", table))
                risky = _risky_type(action, dialect)
                if risky:
                    out.append(("GM018", f"{shown}: new column {risky}", table))
                volatile = _volatile_default(action)
                if volatile:
                    out.append(("GM014", f"{shown}: new column {col} has a volatile default ({volatile}) that "
                                         "differs per row, so Postgres rewrites the whole table under an "
                                         "exclusive lock", table))
                if not action.args.get("exists"):
                    out.append(("GM006", f"{shown}: ADD COLUMN {col} has no IF NOT EXISTS", table))
            elif isinstance(action, exp.Drop):
                kind = str(action.args.get("kind") or "").upper()
                if kind == "COLUMN":
                    cols = ", ".join(c.name for c in action.args.get("tables") or [] if getattr(c, "name", ""))
                    out.append(("GM003", f"{shown}: drops column {cols or '(unnamed)'}", table))
                    if not action.args.get("exists"):
                        out.append(("GM006", f"{shown}: DROP COLUMN {cols} has no IF EXISTS", table))
                elif kind == "CONSTRAINT":
                    names = [c.name for c in action.args.get("tables") or [] if getattr(c, "name", "")]
                    what = ", ".join(names) or "(unnamed)"
                    hint = ""
                    for suffix, label in (("_pkey", "a primary key"), ("_fkey", "a foreign key"),
                                          ("_key", "a unique key"), ("_check", "a check")):
                        if any(n.endswith(suffix) for n in names):
                            hint = f" (the name suggests {label})"
                            break
                    out.append(("GM023", f"{shown}: drops constraint {what}{hint}", table))
            elif isinstance(action, exp.AlterColumn):
                col = action.name
                if action.args.get("dtype") is not None:
                    out.append(("GM005", f"{shown}: changes the type of {col} to "
                                         f"{action.args['dtype'].sql(dialect=dialect)}", table))
                elif action.args.get("allow_null") is False and not action.args.get("drop"):
                    out.append(("GM007", f"{shown}: SET NOT NULL on {col} scans every row under an exclusive "
                                         "lock", table))
            elif isinstance(action, exp.AddConstraint):
                kinds = {type(n) for n in action.find_all(exp.ForeignKey, exp.CheckColumnConstraint,
                                                          exp.UniqueColumnConstraint, exp.PrimaryKey)}
                validates = kinds & {exp.ForeignKey, exp.CheckColumnConstraint}
                if validates and not tree.args.get("not_valid"):
                    what = "FOREIGN KEY" if exp.ForeignKey in validates else "CHECK"
                    out.append(("GM008", f"{shown}: adds a {what} constraint without NOT VALID, so every row "
                                         "is checked under a lock", table))
                if kinds & {exp.UniqueColumnConstraint, exp.PrimaryKey}:
                    what = "PRIMARY KEY" if exp.PrimaryKey in kinds else "UNIQUE"
                    out.append(("GM008", f"{shown}: adds a {what} constraint, which builds its index while "
                                         "writes are blocked", table))
            elif isinstance(action, exp.AlterSet):
                option_expr = action.args.get("option")
                option = (option_expr.name if isinstance(option_expr, exp.Var) else str(option_expr or "")).upper()
                if option == "UNLOGGED":
                    out.append(("GM022", f"{shown}: SET UNLOGGED rewrites the whole table under an exclusive "
                                         "lock, and rows can be lost after a crash", table))
                elif option == "LOGGED":
                    out.append(("GM022", f"{shown}: SET LOGGED rewrites the whole table under an exclusive "
                                         "lock", table))
            elif isinstance(action, exp.RenameColumn):
                out.append(("GM009", f"{shown}: renames column {action.this.name} to "
                                     f"{action.args['to'].name}", table))
            elif isinstance(action, exp.AlterRename):
                out.append(("GM009", f"{shown}: renames the table to {_name(action.this) or '?'}", table))
    elif isinstance(tree, exp.Create):
        kind = str(tree.args.get("kind") or "").upper()
        if kind == "INDEX" and isinstance(tree.this, exp.Index):
            table = _name(tree.this.args.get("table"))
            index = tree.this.name or "(unnamed)"
            if tree.args.get("concurrently"):
                if in_tx:
                    out.append(("GM011", f"CREATE INDEX CONCURRENTLY {index} is inside a transaction block",
                                table))
            else:
                out.append(("GM002", f"{table or 'the table'}: CREATE INDEX {index} without CONCURRENTLY "
                                     "blocks writes while the index is built", table))
            if not tree.args.get("exists"):
                out.append(("GM006", f"CREATE INDEX {index} has no IF NOT EXISTS", table))
        elif kind == "TABLE":
            target = tree.this.this if isinstance(tree.this, exp.Schema) else tree.this
            properties = tree.args.get("properties")
            temporary = any(isinstance(p, exp.TemporaryProperty)
                            for p in (properties.expressions if properties else []))
            name = _name(target)
            shown = name or "the table"
            if not temporary:
                if tree.args.get("replace"):
                    out.append(("GM020", f"{shown}: CREATE OR REPLACE TABLE drops the old table and its rows", name))
                elif not tree.args.get("exists"):
                    out.append(("GM006", f"CREATE TABLE {name or '?'} has no IF NOT EXISTS", None))
            if not temporary and isinstance(tree.this, exp.Schema):
                for column in tree.this.expressions:
                    risky = _risky_type(column, dialect) if isinstance(column, exp.ColumnDef) else None
                    if risky:
                        out.append(("GM018", f"{shown}: column {risky}", name))
                small = None if dialect in _BIG_INT_DIALECTS else _small_key(tree.this)
                if small:
                    out.append(("GM019", f"{shown}: primary key {small[0]} is {small[1]}, which runs out at "
                                         f"{small[2]}; use bigint", name))
    elif isinstance(tree, exp.Drop):
        kind = str(tree.args.get("kind") or "").upper()
        names = [n for n in (_name(t) for t in tree.args.get("tables") or [tree.this]) if n]
        shown = ", ".join(names) or "?"
        if kind in ("TABLE", "SCHEMA", "DATABASE"):
            for name in names or [None]:
                out.append(("GM004", f"drops {kind.lower()} {name or shown}"
                                     + (" with CASCADE: dependent objects go too" if tree.args.get("cascade") else ""),
                            name if kind == "TABLE" else None))
        elif kind == "INDEX":
            if tree.args.get("concurrently"):
                if in_tx:
                    out.append(("GM011", f"DROP INDEX CONCURRENTLY {shown} is inside a transaction block", None))
            else:
                out.append(("GM002", f"DROP INDEX {shown} without CONCURRENTLY blocks reads and writes of its "
                                     "table until it is done", None))
        if kind in ("TABLE", "SCHEMA", "DATABASE", "INDEX", "VIEW") and not tree.args.get("exists"):
            out.append(("GM006", f"DROP {kind} {shown} has no IF EXISTS", None))
    elif isinstance(tree, (exp.Update, exp.Delete)):
        if tree.args.get("where") is None:
            table = _name(tree.this)
            verb = "UPDATE" if isinstance(tree, exp.Update) else "DELETE"
            out.append(("GM012", f"{table or 'the table'}: {verb} without WHERE touches every row in one "
                                 "statement", table))
    elif isinstance(tree, exp.TruncateTable):
        for t in tree.expressions:
            out.append(("GM012", f"{_name(t) or 'the table'}: TRUNCATE removes every row and takes an exclusive "
                                 "lock", _name(t)))
    elif _setting(tree, "session_replication_role") == "replica":
        out.append(("GM017", "SET session_replication_role = replica switches off foreign keys and triggers for the "
                             "whole session", None))
    return out


def _setting(tree: exp.Expression, name: str) -> str | None:
    """The value a SET statement gives to `name`, in lower case, or None."""
    for item in tree.expressions if isinstance(tree, exp.Set) else []:
        pair = item.this
        if isinstance(pair, exp.EQ) and pair.this.name.lower() == name:
            return (pair.expression.name or pair.expression.sql()).lower()
    return None


def _raw_statement(text: str, dialect: str) -> list[tuple] | None:
    """(rule, message, table[, severity]) for the commands sqlglot does not model; None for any other statement."""
    text = _COMMENT.sub(lambda m: m.group(1) or " ", text).strip()

    def plain(ref: str | None) -> str | None:
        return re.sub(r"\s*\.\s*", ".", ref).replace('"', "").strip().lower() if ref else None

    grant = _GRANT.match(text)
    if grant:
        if not re.search(r"(?i)(?:^|,)\s*(?:ROLE\s+)?PUBLIC\b", grant["roles"]):
            return []
        rights = [r.strip().upper() for r in re.sub(r"\([^)]*\)", "", grant["rights"]).split(",")]
        target = re.sub(r"(?i)^TABLE\s+", "", " ".join(grant["object"].split()))
        return [("GM021", f"GRANT {', '.join(rights)} ON {target} TO PUBLIC gives every user these rights, now and in "
                          "the future", plain(target) if re.fullmatch(_REF, target) else None,
                 "warn" if _READ_RIGHTS.issuperset(rights) else "error")]
    if dialect != "postgres":
        return None
    first = text.split(None, 1)[0].upper() if text else ""
    trigger = _TRIGGER.match(text)
    if trigger:
        table, name = plain(trigger["table"]), trigger["trigger"]
        if trigger["action"].upper() != "DISABLE":
            return []
        if name.upper() == "ALL":
            return [("GM017", f"{table}: DISABLE TRIGGER ALL switches off foreign keys until they are enabled again; "
                              "broken references can get in and stay", table)]
        what = "the triggers people made do" if name.upper() == "USER" else f"the work of trigger {name} does"
        return [("GM017", f"{table}: DISABLE TRIGGER {name}: {what} not happen until somebody enables it again", table,
                 "warn")]
    if first.startswith("VACUUM"):
        m = _VACUUM.match(text)
        if not re.search(r"(?i)\bFULL\b(?!\s+(?:FALSE|OFF|0)\b)", m["options"] or ""):
            return []
        table = plain(m["table"])
        return [("GM013", f"{table or 'every table'}: VACUUM FULL rewrites the whole table while every reader and "
                          "writer waits", table)]
    if first == "CLUSTER":
        table = plain(_CLUSTER.match(text)["table"])
        return [("GM013", f"{table or 'every clustered table'}: CLUSTER rewrites the whole table while every reader "
                          "and writer waits", table)]
    if first.startswith("REINDEX"):
        m = _REINDEX.match(text)
        if m is None or re.search(r"(?i)\bCONCURRENTLY\b", text):
            return []
        kind, name = m["kind"].lower(), plain(m["name"])
        return [("GM013", f"REINDEX {kind.upper()} {name} without CONCURRENTLY blocks writes until it is done",
                 name if kind == "table" else None)]
    if first == "REFRESH":
        m = _REFRESH.match(text)
        if m is None or m["table"].upper() == "CONCURRENTLY":
            return []
        view = plain(m["table"])
        if re.search(r"(?i)\bWITH\s+NO\s+DATA\b", m["rest"]):
            return [("GM016", f"{view}: REFRESH MATERIALIZED VIEW ... WITH NO DATA empties the view, so it cannot be "
                              "read until the next refresh", view)]
        return [("GM016", f"{view}: REFRESH MATERIALIZED VIEW without CONCURRENTLY blocks every reader until the "
                          "refresh is done", view)]
    if first == "LOCK":
        m = _LOCK.match(text)
        if m is None:
            return []
        mode = " ".join((m["mode"] or "ACCESS EXCLUSIVE").upper().split())
        light = mode in _LIGHT_LOCKS
        what = "takes a light lock" if light else "stops other sessions"
        return [("GM015", f"{table}: LOCK TABLE in {mode} mode {what} until the transaction ends", table,
                 "info" if light else "warn")
                for table in (plain(re.sub(r"(?i)^\s*ONLY\s+|[\s*]+$", "", ref)) for ref in m["tables"].split(","))]
    return None


def _transaction_edge(text: str) -> str | None:
    """"begin" or "end" for a statement that opens or closes a transaction, else None."""
    words = text.upper().split(None, 2)[:2]
    first, second = (words + ["", ""])[:2]
    if first == "START" and second == "TRANSACTION":
        return "begin"
    if first == "BEGIN" and second in ("", "TRANSACTION", "WORK", "ISOLATION", "READ", "DEFERRABLE", "NOT"):
        return "begin"
    if first == "COMMIT" or (first == "ROLLBACK" and second != "TO"):
        return "end"
    if first == "END" and second in ("", "TRANSACTION", "WORK"):
        return "end"
    return None


def _locked_tables(tree: exp.Expression) -> list[str]:
    """The existing tables a statement takes a schema lock on."""
    if isinstance(tree, exp.Alter) and str(tree.args.get("kind") or "").upper() == "TABLE":
        names = [_name(tree.this)]
    elif isinstance(tree, exp.Create) and isinstance(tree.this, exp.Index) and not tree.args.get("concurrently"):
        names = [_name(tree.this.args.get("table"))]
    elif isinstance(tree, exp.Drop) and str(tree.args.get("kind") or "").upper() == "TABLE":
        names = [_name(t) for t in tree.args.get("tables") or [tree.this]]
    elif isinstance(tree, exp.TruncateTable):
        names = [_name(t) for t in tree.expressions]
    else:
        names = []
    return [n for n in names if n]


def _created_table(tree: exp.Expression) -> str | None:
    """The table a statement creates. A new materialized view counts too: nobody reads it yet."""
    if not isinstance(tree, exp.Create):
        return None
    if str(tree.args.get("kind") or "").upper() == "TABLE" or tree.find(exp.MaterializedProperty):
        return _name(tree.this.this if isinstance(tree.this, exp.Schema) else tree.this)
    return None


def _matches(a: str, b: str) -> bool:
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def lint_statements(statements: list[tuple[int, str]], dialect: str = "postgres",
                    table_info: Callable[[list[str]], dict[str, dict] | None] | None = None,
                    ) -> tuple[list[MigrationFinding], list[dict[str, Any]], int]:
    """Check the statements of ONE migration, in order. `statements` is (number, sql) per statement.

    `table_info(refs)` returns catalog metadata per table ({"rows": ..., "bytes": ...}), as
    lint_files.Metadata.for_tables does. Returns (findings ranked worst first, statements that could not be
    analyzed, how many statements were DDL or data changes)."""
    dialect = dialect.lower()
    findings: list[MigrationFinding] = []
    unchecked: list[dict[str, Any]] = []
    created: set[str] = set()
    quoted: dict[str, str] = {}         # table as findings name it -> quoted reference, for names written in quotes
    checked = 0
    tx_start: int | None = None
    tx_locked: dict[str, int] = {}      # existing table -> first statement that locks it, in the open transaction
    tx_backfill: int | None = None
    lock_timeout_set = False
    first_lock: tuple[int, str] | None = None

    def close_transaction() -> None:
        nonlocal tx_start, tx_backfill
        if tx_start is not None:
            if len(tx_locked) >= 2:
                findings.append(MigrationFinding(
                    "GM010", RULE_DOCS["GM010"][0],
                    f"the transaction that starts at statement {tx_start} takes locks on {len(tx_locked)} existing "
                    f"tables ({', '.join(sorted(tx_locked)[:5])}) and holds them all until COMMIT", tx_start))
            elif tx_locked and tx_backfill is not None:
                findings.append(MigrationFinding(
                    "GM010", RULE_DOCS["GM010"][0],
                    f"the transaction that starts at statement {tx_start} changes the schema of "
                    f"{next(iter(sorted(tx_locked)))} and rewrites data (statement {tx_backfill}): the schema "
                    "lock is held for the whole backfill", tx_start))
        tx_start, tx_backfill = None, None
        tx_locked.clear()

    for number, sql in statements[:MAX_STATEMENTS]:
        text = sql.strip()
        edge = _transaction_edge(text)
        if edge is not None:
            close_transaction()
            tx_start = number if edge == "begin" else None
            continue
        entries = _raw_statement(text, dialect)
        tree = _parse(_WITH_DATA.sub("", text), dialect) if entries is None else None
        if entries is None:
            if isinstance(tree, exp.Set):
                lock_timeout_set = lock_timeout_set or _setting(tree, "lock_timeout") is not None
            elif tree is None or isinstance(tree, exp.Command):
                if _DDL_START.match(text):
                    checked += 1
                    unchecked.append({"statement": number, "reason": "Gulliver does not model this DDL form; it was "
                                                                     "not checked"})
                continue
            elif not isinstance(tree, (exp.Alter, exp.Create, exp.Drop, exp.Update, exp.Delete, exp.TruncateTable)):
                continue
            entries = _statement(tree, dialect, tx_start is not None)
            if isinstance(tree, exp.Set) and not entries:
                continue
        checked += 1
        for rule, message, table, *severity in entries:
            if rule in POSTGRES_ONLY and dialect != "postgres":
                continue
            is_new = table is not None and any(_matches(table, c) for c in created)
            if is_new and rule in NEW_TABLE_SKIPS:
                continue
            findings.append(MigrationFinding(rule, severity[0] if severity else RULE_DOCS[rule][0], message, number,
                                             table))
        if tree is None:
            continue
        altered = _name(tree.this) if (isinstance(tree, exp.Alter)
                                       and str(tree.args.get("kind") or "").upper() == "TABLE") else None
        if altered and any(isinstance(a, exp.AddConstraint) for a in tree.args.get("actions") or []):
            for f in findings:
                if f.rule == "GM023" and f.severity != "info" and f.table and _matches(f.table, altered):
                    f.severity = "info"
                    f.message += "; this migration adds a constraint to the table again"
        if tx_start is not None:
            for locked in _locked_tables(tree):
                if not any(_matches(locked, c) for c in created):
                    tx_locked.setdefault(locked, number)
        if tx_start is not None and isinstance(tree, (exp.Update, exp.Delete)):
            target = _name(tree.this)
            if not (target and any(_matches(target, c) for c in created)):
                tx_backfill = tx_backfill or number
        if altered and first_lock is None and not lock_timeout_set and not any(_matches(altered, c) for c in created):
            first_lock = (number, altered)
        new = _created_table(tree)
        if new:
            created.add(new)
        for node in tree.find_all(exp.Table):
            plain = _name(node)
            if plain and plain not in quoted and any(
                    isinstance(node.args.get(k), exp.Identifier) and node.args[k].args.get("quoted")
                    for k in ("this", "db", "catalog")):
                quoted[plain] = TableRef(node, dialect).sql()
    close_transaction()
    if first_lock is not None and dialect == "postgres":
        findings.append(MigrationFinding(
            "GM024", RULE_DOCS["GM024"][0],
            f"{first_lock[1]}: ALTER TABLE without SET lock_timeout first: while it waits for its lock, every new query "
            "on the table waits behind it", first_lock[0], first_lock[1]))

    if table_info is not None:
        refs = sorted({f.table for f in findings if f.table})
        try:
            # a name the migration writes in quotes ("Order", s."odd.name") is looked up quoted, so it is the
            # same table the statement changes (identifiers.py); plain names are looked up as before
            found = table_info([quoted.get(r, r) for r in refs]) or {}
            infos = {r: found.get(quoted.get(r, r).lower()) or found.get(r) for r in refs}
        except Exception:  # sizes are a bonus: a catalog problem must not hide the findings
            infos = {}
        for f in findings:
            info = infos.get(f.table or "")
            if not info:
                continue
            f.table_rows = info.get("rows") if isinstance(info.get("rows"), int) else None
            f.table_bytes = info.get("bytes") if isinstance(info.get("bytes"), int) else None
            if f.rule in SIZE_RULES and f.table_rows is not None:
                if f.table_rows >= BIG_TABLE_ROWS:
                    f.severity = "error"
                    f.message += f" ({f.table_rows:,} rows: this will block for a long time)"
                elif f.table_rows < SMALL_TABLE_ROWS:
                    f.severity = "info"
                    f.message += f" ({f.table_rows:,} rows: small, so the lock is short)"
    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], -(f.table_rows or -1), f.statement, f.rule))
    return findings, unchecked, checked


def cap_severity(findings: list[MigrationFinding], ceiling: str = "warn") -> None:
    """Auto-detected migration files: report, but never above `ceiling` (a lint run that passed still passes)."""
    for f in findings:
        if SEVERITY_ORDER[f.severity] < SEVERITY_ORDER[ceiling]:
            f.severity = ceiling


def lint_sql(sql: str, dialect: str = "postgres",
             table_info: Callable[[list[str]], dict[str, dict] | None] | None = None) -> dict[str, Any]:
    """Lint the text of one migration (any number of statements). No database is needed; nothing runs."""
    from .lint_files import split_statements

    dialect = (dialect or "postgres").lower()
    try:
        chunks = split_statements(sql, dialect)
    except SqlglotError as exc:
        return {"status": "error", "action": "migration_lint", "error": f"Could not read the SQL for dialect "
                f"'{dialect}': {str(exc).splitlines()[0]}", "next_step": "Check the SQL and the dialect."}
    statements = [(c.index, c.text(sql)) for c in chunks]
    findings, unchecked, checked = lint_statements(statements, dialect, table_info)
    counts = {s: sum(1 for f in findings if f.severity == s) for s in ("error", "warn", "info")}
    status = "block" if counts["error"] else ("warn" if counts["warn"] or unchecked else "ok")
    if counts["error"]:
        step = "Fix the errors before this migration runs; each finding has a fix."
    elif counts["warn"]:
        step = "Read the warnings: each one is a lock, a rewrite or a breaking change. Each finding has a fix."
    elif not checked:
        step = "No DDL or data change found. For SELECT statements use gulliver_lint."
    else:
        step = "No risky migration pattern found."
    if table_info is None and any(f.rule in SIZE_RULES for f in findings):
        step += " Pass a connection to rank the findings by table size."
    out: dict[str, Any] = {"status": status, "action": "migration_lint", "dialect": dialect,
                           "statements": len(statements), "checked": checked, "counts": counts,
                           "findings": [f.as_dict() for f in findings[:MAX_FINDINGS]], "next_step": step}
    if len(findings) > MAX_FINDINGS:
        out["truncated"] = len(findings)
    if len(statements) > MAX_STATEMENTS:
        out["statements_checked"] = MAX_STATEMENTS
    if unchecked:
        out["unchecked"] = unchecked[:MAX_FINDINGS]
    return out


def lint_for_agent(settings: Any, sql: str, dialect: str | None = None,
                   connection: str | None = None) -> dict[str, Any]:
    """The MCP tool and `gulliver lint --migrations "SQL"`: with a connection, findings carry the table sizes
    from its catalog (metadata only) and are ranked by them."""
    if connection is None:
        return lint_sql(sql, dialect or "postgres")
    from .core import _engine
    from .engines import EngineError, dialect_for
    from .lint_files import Metadata

    conn = settings.connection(connection)
    engine_dialect = dialect_for(conn.engine)
    if dialect and dialect != engine_dialect:
        result = lint_sql(sql, dialect)
        result["notes"] = [f"Connection {conn.name} is {conn.engine}, not {dialect}: table sizes were not read."]
        return result
    try:
        with _engine(settings, conn.name) as (_, engine):
            metadata = Metadata(engine)
            result = lint_sql(sql, engine_dialect, metadata.for_tables)
    except EngineError as exc:
        result = lint_sql(sql, engine_dialect)
        result["notes"] = [f"Could not open connection {conn.name} for table sizes: {exc}"]
        return result
    result["connection"] = conn.name
    if metadata.notes:
        result["notes"] = metadata.notes[:20]
    return result


def render_text(result: dict[str, Any]) -> str:
    if result.get("status") == "error":
        return f"error: {result.get('error')}\n\nnext: {result.get('next_step', '')}"
    lines = []
    if not result["findings"]:
        lines.append("No risky migration pattern found.")
    for f in result["findings"]:
        size = f" [{f['table_rows']:,} rows]" if f.get("table_rows") is not None else ""
        lines.append(f"{f['severity']:5} {f['rule']} {f['name']} (statement {f['statement']}){size}: {f['message']}"
                     f"\n      fix: {f['fix']}")
    for u in result.get("unchecked") or []:
        lines.append(f"note: statement {u['statement']}: {u['reason']}")
    for note in result.get("notes") or []:
        lines.append(f"note: {note}")
    lines.append(f"\nnext: {result.get('next_step', '')}")
    return "\n".join(lines)
