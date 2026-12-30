"""An Airflow DAG that runs Gulliver before and after a scheduled query.

preflight blocks a query over the budget (exit 2); check fails the run when a
data check fails (exit 4). Both stop the pipeline. The steps live in pipeline.py
so they can be tested without Airflow.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

try:  # Airflow 3
    from airflow.providers.standard.operators.bash import BashOperator
except ImportError:  # Airflow 2
    from airflow.operators.bash import BashOperator

from airflow import DAG

HERE = Path(__file__).resolve().parent
PIPELINE = HERE / "pipeline.py"
CONFIG = HERE / "gulliver.toml"


def _step(step: str, extra: str = "") -> str:
    command = f'"{sys.executable}" "{PIPELINE}" {step} --config "{CONFIG}"'
    return f"{command} {extra}".strip()


with DAG(
    dag_id="gulliver_daily_events",
    description="Scheduled query guarded by Gulliver preflight and a data check",
    schedule="@daily",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    default_args={"retries": 0},
) as dag:
    preflight = BashOperator(task_id="preflight", bash_command=_step("preflight"))
    run_query = BashOperator(task_id="run_query", bash_command=_step("run"))
    check_events = BashOperator(task_id="check_events", bash_command=_step("check"))
    preflight >> run_query >> check_events
