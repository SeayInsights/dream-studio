"""The mount proof run inside WSL bubblewrap before provider code."""

BOUNDARY_PROBE = """
from pathlib import Path
import os
import sys

valid = (Path('/workspace').is_dir() and not Path('/mnt/c').exists()
         and not Path('/etc/shadow').exists())
release = os.uname().release
allowed_mounts = {
    '/', '/usr', '/usr/lib/wsl/drivers', '/usr/lib/wsl/lib',
    '/lib', '/lib/wsl/drivers', '/lib/wsl/lib', '/lib64',
    '/usr/lib/modules/' + release, '/lib/modules/' + release,
    '/etc/ssl/certs', '/etc/resolv.conf', '/etc/hosts', '/etc/nsswitch.conf',
    '/proc', '/dev', '/dev/null', '/dev/zero', '/dev/full',
    '/dev/random', '/dev/urandom', '/dev/tty', '/dev/pts',
    '/tmp', '/workspace', '/opt/dream-studio-provider',
    '/run/secrets/provider.json',
}
for line in Path('/proc/self/mountinfo').read_text().splitlines():
    before, separator, after = line.partition(' - ')
    if not separator:
        valid = False
        break
    fields = before.split()
    mount = fields[4] if len(fields) > 4 else ''
    fs = after.split()[0] if after.split() else ''
    if mount not in allowed_mounts:
        valid = False
        break
    if fs in ('9p', 'drvfs') and 'path=' in after and mount != '/workspace':
        valid = False
        break
sys.exit(0 if valid else 1)
"""
