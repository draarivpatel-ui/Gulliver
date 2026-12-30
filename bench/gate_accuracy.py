"""Measure what Gulliver's gate catches and what it lets through.

    python bench/gate_accuracy.py

One readable case file (`bench/gate_accuracy_cases.toml`, 70 cases) holds good queries and queries with a
known mistake. Each case says what should happen; the script runs every case through Gulliver's real
preflight gate on a local synthetic DuckDB database (no account, no model call), compares the outcome
with the expectation, and prints caught / missed / false alarms per kind of mistake. Bad numbers are
left in: a "miss" is a real gap, not something to hide.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import duckdb

from gulliver import __version__, core
from gulliver.config import load_settings

CORPUS = Path(__file__).with_name("gate_accuracy_cases.toml")


def build_db(path: Path) -> None:
    con = duckdb.connect(str(path))
    con.execute("create table events (event_date date, user_id int, amount int)")
    con.execute("create table users (id int, balance int)")
    con.execute("create table orders (id int, user_id int, amount int)")
    con.execute("create table one (id int, amount int)")
    con.execute("create table many (one_id int, qty int)")
    con.close()


def load_cases() -> list[dict[str, str]]:
    from gulliver.config import tomllib

    with CORPUS.open("rb") as fh:
        return list(tomllib.load(fh).get("case") or [])


def main() -> int:
    cases = load_cases()
    if not cases:
        print(f"No cases in {CORPUS}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "lake.duckdb"
        build_db(db)
        cfg = Path(tmp) / "gulliver.toml"
        cfg.write_text(
            f'[connections.lake]\nengine = "duckdb"\npath = "{db.as_posix()}"\n',
            encoding="utf-8",
        )
        os.environ["GULLIVER_CONFIG"] = str(cfg)
        settings = load_settings()

        by_kind: dict[str, dict[str, int]] = {}
        misses: list[str] = []
        false_alarms: list[str] = []
        for case in cases:
            result = core.preflight(settings, case["sql"])
            blocked = result["status"] == "block"
            want_block = case["expect"] == "block"
            bucket = by_kind.setdefault(
                case["kind"], {"cases": 0, "caught": 0, "missed": 0, "warned": 0, "false_alarms": 0}
            )
            bucket["cases"] += 1
            if result.get("gate", {}).get("warnings"):
                bucket["warned"] += 1
            if want_block:
                if blocked:
                    bucket["caught"] += 1
                else:
                    bucket["missed"] += 1
                    misses.append(case["id"])
            else:
                if blocked:
                    bucket["false_alarms"] += 1
                    false_alarms.append(case["id"])

    print(f"Gulliver {__version__} gate accuracy (DuckDB, local synthetic data, no account or model call)")
    print(f"Cases: bench/{CORPUS.name} ({len(cases)} rows)")
    print()
    print(f"{'kind':<28} {'cases':>5} {'caught':>7} {'missed':>7} {'warned':>7} {'false alarms':>13}")
    print(f"{'-' * 28} {'-' * 5} {'-' * 7} {'-' * 7} {'-' * 7} {'-' * 13}")
    for kind, counts in by_kind.items():
        good = kind == "good"
        print(
            f"{kind:<28} {counts['cases']:>5} "
            f"{(counts['cases'] - counts['false_alarms']) if good else counts['caught']:>7} "
            f"{counts['missed']:>7} {counts['warned']:>7} {counts['false_alarms']:>13}"
        )
    print()
    print(f"Missed bad queries: {', '.join(misses) if misses else 'none'}")
    print(f"False alarms on good queries: {', '.join(false_alarms) if false_alarms else 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
