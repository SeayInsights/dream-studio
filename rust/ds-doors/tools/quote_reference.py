"""Price turns and round floats through the Python code, for `tests/quote_parity.rs`.

argv: kind inputs.json       kind is `round` or `quote`; the answer is printed as JSON.

  round: {"bits": ["<u64 as decimal text>", ...]}  -> {"rounded": "repr,repr,..."}
         `round(x, 6)` of each double, spelled as `repr` (the doubles travel as their bit
         patterns, so no decimal parsing stands between the two sides).
  quote: {"turns": [[model, [input, output, cache_write, cache_read]], ...]}
         -> {"quotes": [[repr of cost_usd or null, cost_status], ...]}
         `core.pricing.claude_models.quote_cost`, the function `ds usage record` prices with.

This script touches no database and no home directory.
"""

from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from core.pricing.claude_models import TurnCounts, quote_cost  # noqa: E402


def main() -> None:
    kind = sys.argv[1]
    with open(sys.argv[2], encoding="utf-8") as fh:
        inputs = json.load(fh)
    if kind == "round":
        xs = [struct.unpack("<d", struct.pack("<Q", int(b)))[0] for b in inputs["bits"]]
        out = {"rounded": ",".join(repr(round(x, 6)) for x in xs)}
    elif kind == "quote":
        quotes = []
        for model, counts in inputs["turns"]:
            q = quote_cost(model, TurnCounts(*counts))
            quotes.append([None if q.cost_usd is None else repr(q.cost_usd), q.cost_status])
        out = {"quotes": quotes}
    else:
        raise SystemExit(f"unknown kind {kind}")
    sys.stdout.write(json.dumps(out))


main()
