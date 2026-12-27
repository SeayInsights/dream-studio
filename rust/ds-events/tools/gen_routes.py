"""Write rust/ds-events/routes.json from the Python event type registry.

    py rust/ds-events/tools/gen_routes.py            # rewrite routes.json
    py rust/ds-events/tools/gen_routes.py --stdout   # print it (the parity test uses this)

Run from the repository root. The output is sorted so a diff shows only real changes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from config.event_type_registry import all_entries  # noqa: E402


def render() -> str:
    table = {e.event_type: list(e.routes_to) for e in all_entries()}
    return json.dumps(dict(sorted(table.items())), indent=2) + "\n"


if __name__ == "__main__":
    text = render()
    if "--stdout" in sys.argv:
        sys.stdout.write(text)
    else:
        target = Path(__file__).resolve().parents[1] / "routes.json"
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
