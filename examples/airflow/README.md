# Airflow pipeline with a budget and a data check

A scheduled job is where an expensive query repeats itself every night. This example
runs `gulliver preflight` before the query and `gulliver check` after it. A blocked
query (exit 2) stops the pipeline before it runs. A failed check (exit 4) fails the
last task, so Airflow marks the run as failed and the person on call sees the receipt.

## Try the pipeline steps locally

From this folder (`examples/airflow`):

```bash
python -m pip install gulliver-mcp==0.9.0
gulliver demo demo.duckdb --events 100000
python pipeline.py preflight      # exit 2: Blocked, estimated scan over the 1,000 B limit
python pipeline.py check          # exit 4: DATA CHECK FAILED, rows=100000 min_rows=1000000
```

The config in `gulliver.toml` is set up to show both failures on the demo database:
`max_bytes = 1000` blocks the query, and the `events_volume` check wants 1,000,000
rows while the demo has 100,000. To see the pipeline pass, raise `max_bytes` (for
example `5000000`) and lower `min_rows` to `1000`, then run:

```bash
python pipeline.py preflight      # exit 0
python pipeline.py run            # exit 0, prints the rows and the receipt id
python pipeline.py check          # exit 0
```

## Use it in Airflow

Install Airflow in the environment where the scheduler and workers run, and install
`gulliver-mcp` there too (`python -m pip install -r requirements.txt` plus
`gulliver-mcp`). Put `gulliver.toml`, `dag.py` and `pipeline.py` in the DAGs folder
(or copy `dag.py` to the DAGs folder and keep the other two in a fixed folder, then
update `HERE` in `dag.py`). Point `gulliver.toml` at your warehouse and set the budget
and checks that fit it.

The DAG has three tasks in a row:

- `preflight` (`python pipeline.py preflight`): `gulliver preflight` on the SQL.
- `run_query` (`python pipeline.py run`): runs the query inside the budget.
- `check_events` (`python pipeline.py check`): runs the named check `events_volume`.

What the person on call sees when a task fails is the task log, which starts with
`Gulliver: BLOCKED (exit 2)` or `Gulliver: DATA CHECK FAILED (exit 4)` followed by
Gulliver's receipt (for a failed check: the table with the failed check, its detail
and the next step). Airflow marks the run failed because the BashOperator exits with
Gulliver's non-zero code.

## Versions tested with

- Gulliver 0.9.0
- Python 3.11 / 3.14
- The `preflight`, `run` and `check` steps in `pipeline.py` were run on the demo
  database: blocked query exit 2, failed check exit 4, passing query and check exit 0
  (`tests/test_airflow_example.py`).
- Airflow itself was not installed in the check environment (no Airflow server on
  Windows), so `dag.py` was not run in a scheduler. It uses `BashOperator` from
  `airflow.providers.standard.operators.bash` (Airflow 3) with a fallback to
  `airflow.operators.bash` (Airflow 2).
