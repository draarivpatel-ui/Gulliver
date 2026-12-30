"""gulliver top / report: CSV output."""

from __future__ import annotations

import csv
import io

from gulliver.cli import main


def _history(path):
    rows = [
        {"query": "select count(*) from events\nwhere note = 'a,b \"c\"'", "calls": 5, "bytes": 1000,
         "runtime_s": 2.0, "cost_usd": 3.0},
        {"query": "select * from users", "calls": 2, "bytes": 20, "runtime_s": 0.5, "cost_usd": 1.0},
    ]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def test_top_csv_stdout_quotes_multiline_sql(tmp_path, state, capsys):
    history = tmp_path / "history.csv"
    _history(history)
    assert main(["--dsn", str(history.with_suffix(".duckdb")), "top", "--source", f"csv:{history}",
                 "--format", "csv"]) == 0
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert rows and "rank" in rows[0] and "saving_per_month_usd" in rows[0]
    assert any("where note = 'a,b \"c\"'" in r["sql"] for r in rows)
    assert any("\n" in r["sql"] for r in rows)


def test_top_csv_writes_output_file(tmp_path, state, capsys):
    history = tmp_path / "history.csv"
    _history(history)
    out = tmp_path / "top.csv"
    assert main(["--dsn", str(history.with_suffix(".duckdb")), "top", "--source", f"csv:{history}",
                 "--format", "csv", "-o", str(out)]) == 0
    rows = list(csv.DictReader(io.StringIO(out.read_text(encoding="utf-8"))))
    assert len(rows) == 2 and all(r["calls"] for r in rows)


def test_report_csv_spend_per_day(tmp_path, state, capsys, demo_db):
    assert main(["--dsn", demo_db, "run", "select 1 as a"]) == 0
    capsys.readouterr()
    assert main(["--dsn", demo_db, "report", "--format", "csv"]) == 0
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert rows and list(rows[0]) == ["day", "usd", "executions", "bytes", "seconds"]
