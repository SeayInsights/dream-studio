"""Write rust/ds-analytics/analytics_ddl.json from the Python analytics store.

    py rust/ds-analytics/tools/gen_analytics_ddl.py            # rewrite analytics_ddl.json
    py rust/ds-analytics/tools/gen_analytics_ddl.py --stdout   # print it (the parity test uses this)

Run from the repository root. The DDL of the rollup tables, the events fact, the read-model views
and the pricing reference are Python's; the Rust crate runs the same text rather than a copy.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from core.analytics import duckdb_store as store  # noqa: E402
from core.findings.current_status import FINDINGS_CURRENT_STATUS_SQL  # noqa: E402
from core.pricing.claude_models import CLAUDE_MODEL_PRICING  # noqa: E402


def render() -> str:
    table = {
        "rollup_tables_ddl": store._ROLLUP_TABLES_DDL,
        "analytics_tables_ddl": store._ANALYTICS_TABLES_DDL,
        "events_fact_ddl": store._EVENTS_FACT_DDL,
        "projection_views_ddl": store._PROJECTION_VIEWS_DDL,
        "fact_dims": store._FACT_DIMS,
        "findings_current_status_sql": FINDINGS_CURRENT_STATUS_SQL,
        "pricing": {
            model: {k: p[k] for k in ("input", "output", "cache_write", "cache_read")}
            for model, p in CLAUDE_MODEL_PRICING.items()
        },
    }
    return json.dumps(table, indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    text = render()
    if "--stdout" in sys.argv:
        sys.stdout.write(text)
    else:
        target = Path(__file__).resolve().parents[1] / "analytics_ddl.json"
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
