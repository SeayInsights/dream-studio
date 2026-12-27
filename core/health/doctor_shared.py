"""Doctor shared constants — regex patterns and hook-path inventories.

Split out of doctor.py (WO-GF-CORE-HEALTH-SKILLS): data leaf consumed by
doctor_skill_sync.py and doctor_checks.py.
"""

from __future__ import annotations

import re

_CLI_REFERENCE_PATTERN = re.compile(r"py\s+-m\s+interfaces\.cli\.ds")
_ROUTING_BEGIN = "<!-- BEGIN AUTO-ROUTING -->"
_ROUTING_END = "<!-- END AUTO-ROUTING -->"
