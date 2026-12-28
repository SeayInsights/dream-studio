"""`datetime.fromisoformat` as `interfaces/cli/pulse_collector.py::_parse` reads a time, in
microseconds since the epoch (a naive time is UTC), for each string of a JSON list: the
reference for `compat/pulse.rs::iso_micros`. Argument: a file holding the list."""

import json
import sys
from datetime import datetime, timezone


def micros(text):
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


with open(sys.argv[1], encoding="utf-8") as handle:
    print(json.dumps([micros(s) for s in json.load(handle)]))
