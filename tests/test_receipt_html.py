"""gulliver receipt --format html: one self-contained page with every value escaped."""

from __future__ import annotations

from gulliver.cli import build_parser
from gulliver.receipts import render_html


def _receipt(sql="select '<script>alert(1)</script>' as x"):
    return {
        "receipt_id": "gv-1", "action": "run", "status": "ok", "connection": "local", "engine": "duckdb",
        "created_at": "2026-12-30T00:00:00Z", "sql_hash": "abc", "sql": sql,
        "estimate": {"bytes": 1024, "rows": 10, "cost_usd": 0.0, "accuracy": "high", "source": "catalog"},
        "lint": [{"severity": "warn", "rule": "GV001", "name": "select-star", "message": "m <script>",
                  "fix": "f"}],
        "checks": [{"check": "unique", "column": "id", "passed": False, "detail": "<script>alert(2)</script>"}],
        "actual": {"runtime_s": 0.1, "rows": 5, "bytes": 1000, "cost_usd": 0.0},
        "next_step": "Done <b>now</b>",
    }


def test_receipt_html_escapes_sql_and_cells():
    page = render_html(_receipt())
    assert "<script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in page
    assert "&lt;b&gt;now&lt;/b&gt;" in page
    assert page.startswith("<!DOCTYPE html>") and "</html>" in page
    assert "<script src" not in page and "http://" not in page and "https://" not in page


def test_receipt_cli_accepts_html_format():
    args = build_parser().parse_args(["receipt", "latest", "--format", "html", "-o", "receipt.html"])
    assert args.command == "receipt" and args.format == "html" and args.output == "receipt.html"
