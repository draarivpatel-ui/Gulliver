"""The steps of the Airflow example as small CLI calls, so they are easy to run and test.

Used by ``dag.py`` through BashOperator. Each command returns Gulliver's exit code:
0 means OK, 2 means blocked (over budget or unsafe SQL), 3 means a rehearsal or approval is needed, 4 means a data check failed.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "gulliver.toml"
DEFAULT_SQL = (
    "select u.country, count(*) as n from events e join users u on e.user_id = u.user_id "
    "where e.event_type = 'buy' group by 1 order by 2 desc limit 10"
)
DEFAULT_CHECK = "events_volume"


def run_gulliver(args: list[str], config: Path = DEFAULT_CONFIG,
                 python: str = sys.executable) -> subprocess.CompletedProcess[str]:
    """Run one Gulliver CLI command and keep its output for the on-call message."""
    config = Path(config).resolve()
    command = [python, "-m", "gulliver.cli", "--config", str(config), *args]
    # Airflow starts a task in a temporary folder. Paths in gulliver.toml and the receipts belong next to the config.
    return subprocess.run(command, capture_output=True, text=True, check=False, cwd=config.parent)  # noqa: S603


def on_call_message(code: int, output: str) -> str:
    """What the person on call sees when a pipeline step stops."""
    if code == 0:
        return "Gulliver: OK" + (("\n" + output.strip()) if output.strip() else "")
    if code == 2:
        return "Gulliver: BLOCKED (exit 2). The query is over the budget or is not allowed. Do not run it.\n" + output.strip()
    if code == 3:
        return ("Gulliver: WAITING (exit 3). The query needs a rehearsal or the approval of a person first; the next "
                "step is below.\n" + output.strip())
    if code == 4:
        return "Gulliver: DATA CHECK FAILED (exit 4). Fix the data or the pipeline before using it.\n" + output.strip()
    return f"Gulliver: ERROR (exit {code}).\n" + output.strip()


def preflight(sql: str = DEFAULT_SQL, config: Path = DEFAULT_CONFIG) -> int:
    done = run_gulliver(["preflight", "--json", sql], config)
    print(on_call_message(done.returncode, done.stdout or done.stderr))
    return done.returncode


def run_query(sql: str = DEFAULT_SQL, config: Path = DEFAULT_CONFIG) -> int:
    done = run_gulliver(["run", "--json", sql], config)
    print(on_call_message(done.returncode, done.stdout or done.stderr))
    return done.returncode


def check(name: str = DEFAULT_CHECK, config: Path = DEFAULT_CONFIG) -> int:
    done = run_gulliver(["check", name], config)
    print(on_call_message(done.returncode, done.stdout or done.stderr))
    return done.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Gulliver pipeline steps for the Airflow example.")
    parser.add_argument("step", choices=["preflight", "run", "check"])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--sql", default=DEFAULT_SQL, help="SQL for preflight and run")
    parser.add_argument("--name", default=DEFAULT_CHECK, help="check name for check")
    args = parser.parse_args(argv)
    if args.step == "preflight":
        return preflight(args.sql, args.config)
    if args.step == "run":
        return run_query(args.sql, args.config)
    return check(args.name, args.config)


if __name__ == "__main__":
    raise SystemExit(main())
