"""Write rust/ds-doors/pricing.json from `core.pricing.claude_models.CLAUDE_MODEL_PRICING`.

    py rust/ds-doors/tools/gen_pricing.py            # rewrite pricing.json
    py rust/ds-doors/tools/gen_pricing.py --stdout   # print it (the staleness test uses this)

Run from the repository root. The Rust crates price a token report from this file, compiled in,
rather than from a copy that rides inside another crate's generated DDL.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from core.pricing.claude_models import CLAUDE_MODEL_PRICING  # noqa: E402


def render() -> str:
    table = {
        model: {k: p[k] for k in ("input", "output", "cache_write", "cache_read")}
        for model, p in CLAUDE_MODEL_PRICING.items()
    }
    return json.dumps(table, indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    text = render()
    if "--stdout" in sys.argv:
        sys.stdout.write(text)
    else:
        target = Path(__file__).resolve().parents[1] / "pricing.json"
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
