"""The mount proof run inside WSL bubblewrap before provider code."""

BOUNDARY_PROBE = """
from pathlib import Path
import sys

valid = (Path('/workspace').is_dir() and not Path('/mnt/c').exists()
         and not Path('/etc/shadow').exists())
for line in Path('/proc/self/mountinfo').read_text().splitlines():
    before, separator, after = line.partition(' - ')
    if not separator:
        valid = False
        break
    fields = before.split()
    mount = fields[4] if len(fields) > 4 else ''
    fs = after.split()[0] if after.split() else ''
    if fs in ('9p', 'drvfs') and 'path=' in after and mount != '/workspace':
        valid = False
        break
sys.exit(0 if valid else 1)
"""
