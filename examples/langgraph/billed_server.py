"""Start the Gulliver MCP server with a pretend warehouse price on the demo database.

DuckDB is free, so a query on the demo database costs $0.00 and never reaches
``approval_over_usd``. This small wrapper gives the DuckDB engine the same
$1-per-MB price the test suite uses (``BilledDuckDB`` in ``tests/test_flow_duckdb.py``),
so the example can show the ``needs_approval`` answer without a cloud account.

Run it through the example agent (``agent.py`` starts it as its MCP server), or
directly as a stdio MCP server::

    python examples/langgraph/billed_server.py
"""

from __future__ import annotations

import os

from gulliver import core, mcp_server
from gulliver.engines.base import EXACT, Estimate
from gulliver.engines.duckdb_engine import DuckDBEngine


class BilledDuckDB(DuckDBEngine):
    """DuckDB pretending to be a warehouse that charges the example price per MB scanned."""

    billed = True

    def __init__(self, conn, read_only: bool = True):
        super().__init__(conn, read_only=read_only)
        self.usd_per_mb = float(os.environ.get("GULLIVER_EXAMPLE_USD_PER_MB", "1.0"))

    def estimate(self, sql: str) -> Estimate:
        est = super().estimate(sql)
        return Estimate(bytes=est.bytes, rows=est.rows, cost_usd=self.cost_for(est.bytes, None),
                        accuracy=EXACT, source="example billing")

    def cost_for(self, bytes_processed: int | None, runtime_s: float | None) -> float | None:
        if bytes_processed is None:
            return None
        return bytes_processed / 1e6 * self.usd_per_mb


def main() -> None:
    core.get_engine = lambda conn, read_only=True: BilledDuckDB(conn, read_only)  # type: ignore[assignment]
    mcp_server.main()


if __name__ == "__main__":
    main()
