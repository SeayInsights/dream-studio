"""Write rust/ds-spool/required_keys.json from the Python event type registry.

    py rust/ds-spool/tools/gen_required_keys.py            # rewrite required_keys.json
    py rust/ds-spool/tools/gen_required_keys.py --stdout   # print it (the parity test uses this)

Run from the repository root. Only event types that require a payload key are listed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from config.event_type_registry import all_entries  # noqa: E402


def render() -> str:
    table = {
        e.event_type: sorted(e.payload_required_keys)
        for e in all_entries()
        if e.payload_required_keys
    }
    return json.dumps(dict(sorted(table.items())), indent=2) + "\n"


if __name__ == "__main__":
    text = render()
    if "--stdout" in sys.argv:
        sys.stdout.write(text)
    else:
        target = Path(__file__).resolve().parents[1] / "required_keys.json"
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
