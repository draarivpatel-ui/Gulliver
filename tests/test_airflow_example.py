"""The Airflow example's pipeline steps: blocked query exit 2, failed check exit 4, pass exit 0 (#349)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIPELINE_PATH = ROOT / "examples" / "airflow" / "pipeline.py"


def _pipeline():
    spec = importlib.util.spec_from_file_location("airflow_example_pipeline", PIPELINE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


pipeline = _pipeline()


def _config(path: Path, database: str, state: Path, *, max_bytes: int, min_rows: int) -> Path:
    path.write_text(
        f'state_dir = "{state.as_posix()}"\n'
        f"[connections.local]\nengine = \"duckdb\"\npath = \"{Path(database).as_posix()}\"\n"
        "[budget]\nmax_query_usd = 100.0\napproval_over_usd = 0.25\nrehearse_over_usd = 1000.0\n"
        f"day_usd = 100.0\nmax_bytes = {max_bytes}\n"
        f"[checks.events_volume]\ntarget = \"events\"\nmin_rows = {min_rows}\n",
        encoding="utf-8",
    )
    return path


def _step(step: str, config: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(PIPELINE_PATH), step, "--config", str(config), *extra]
    return subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603


def test_the_on_call_message_names_the_reason():
    assert pipeline.on_call_message(0, "") == "Gulliver: OK"
    blocked = pipeline.on_call_message(2, "Blocked: estimated scan over the limit")
    assert blocked.startswith("Gulliver: BLOCKED (exit 2)") and "estimated scan" in blocked
    failed = pipeline.on_call_message(4, "row_count FAIL")
    assert failed.startswith("Gulliver: DATA CHECK FAILED (exit 4)") and "row_count FAIL" in failed
    assert pipeline.on_call_message(3, "").startswith("Gulliver: WAITING (exit 3)")
    assert pipeline.on_call_message(1, "error").startswith("Gulliver: ERROR (exit 1)")


def test_the_pipeline_stops_on_a_blocked_query_and_a_failed_check(demo_db, state, tmp_path):
    config = _config(tmp_path / "gulliver.toml", demo_db, state, max_bytes=1000, min_rows=1000000)

    blocked = _step("preflight", config)
    assert blocked.returncode == 2, blocked.stdout + blocked.stderr
    assert "Gulliver: BLOCKED (exit 2)" in blocked.stdout

    failed = _step("check", config)
    assert failed.returncode == 4, failed.stdout + failed.stderr
    assert "Gulliver: DATA CHECK FAILED (exit 4)" in failed.stdout
    assert "row_count" in failed.stdout and "FAIL" in failed.stdout


def test_the_pipeline_passes_with_a_budget_and_rows(demo_db, state, tmp_path):
    config = _config(tmp_path / "gulliver.toml", demo_db, state, max_bytes=500_000_000, min_rows=1000)

    preflight = _step("preflight", config)
    assert preflight.returncode == 0, preflight.stdout + preflight.stderr
    assert "Gulliver: OK" in preflight.stdout

    run = _step("run", config)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "receipt_id" in run.stdout

    check = _step("check", config)
    assert check.returncode == 0, check.stdout + check.stderr
    assert "Gulliver: OK" in check.stdout
