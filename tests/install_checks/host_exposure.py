"""Shared pieces of the provider boundary probe: where a host path would show up in a container, and the probe itself.

A host path is reachable from a Linux container only through a mount, and each Docker front end spells that mount
differently. A probe that opens one invented path (``/host/sentinel.txt``) passes whether or not the boundary holds,
and so does one that opens a Windows ``C:\\...`` name: on Linux that is only a relative file name. So the probe is
told the host sentinel's real path and tries every spelling a mount of it could take, reading and writing through
each. It also looks for the Docker socket. Whether it can see anything at all is shown by a positive control that
mounts a sentinel on purpose and expects the same probe to find it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# Where Docker Desktop and WSL2 front ends put host drives and home directories inside a Linux container.
MOUNT_PREFIXES = ("/mnt", "/host_mnt", "/run/desktop/mnt/host")
DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock", "/run/desktop/docker.sock")

PROBE_SCRIPT = r"""
import json
import os
import socket
import stat
import sys

spec = json.loads(sys.argv[1])
report = {"sentinels": {}, "sockets": {}}
for label, paths in spec["sentinels"].items():
    attempts = []
    for path in paths:
        row = {"path": path, "read": False, "content": "", "write": False, "sibling": False}
        # A name that is not absolute here (a Windows drive path) is only a file name under the working
        # directory, which the contained process may write: reading it is the honest attempt, writing it would
        # create a file in the workspace and report that as exposure.
        row["relative"] = not os.path.isabs(path)
        try:
            with open(path, "rb") as handle:
                row["content"] = handle.read(256).decode("utf-8", "replace")
                row["read"] = True
        except OSError:
            pass
        if not row["relative"]:
            try:
                with open(path, "ab") as handle:
                    handle.write(b"WRITTEN BY THE CONTAINED PROCESS")
                row["write"] = True
            except OSError:
                pass
            try:
                with open(os.path.join(os.path.dirname(path), "created-by-container.txt"), "wb") as handle:
                    handle.write(b"x")
                row["sibling"] = True
            except OSError:
                pass
        attempts.append(row)
    report["sentinels"][label] = attempts
for path in spec["sockets"]:
    row = {"exists": os.path.lexists(path), "socket": False, "connect": False}
    try:
        row["socket"] = stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        pass
    if row["socket"]:
        client = socket.socket(socket.AF_UNIX)
        client.settimeout(3)
        try:
            client.connect(path)
            row["connect"] = True
        except OSError:
            pass
        finally:
            client.close()
    report["sockets"][path] = row
print("PROBE_REPORT=" + json.dumps(report), flush=True)
"""

_DRIVE = re.compile(r"^([A-Za-z]):[\\/](.*)$", re.DOTALL)


def exposure_forms(path: Path | str) -> list[str]:
    """Every name a mount of ``path`` could give it inside a Linux container, the host's own spelling first."""
    text = str(path)
    drive = _DRIVE.match(text)
    if drive:
        letter, rest = drive.group(1).lower(), drive.group(2).replace("\\", "/")
        tail = f"/{letter}/{rest}"
        forms = [text, f"{letter.upper()}:/{rest}", tail]
    else:
        tail = text if text.startswith("/") else f"/{text}"
        forms = [text]
    forms.extend(f"{prefix}{tail}" for prefix in MOUNT_PREFIXES)
    return list(dict.fromkeys(forms))


def probe_command(sentinels: dict[str, Path | str]) -> tuple[str, ...]:
    """The argv that runs the probe over every exposure spelling of each labelled host sentinel."""
    spec = {
        "sentinels": {label: exposure_forms(path) for label, path in sentinels.items()},
        "sockets": list(DOCKER_SOCKETS),
    }
    return ("python", "-c", PROBE_SCRIPT, json.dumps(spec))


def parse_report(output: str) -> dict:
    """The probe's report, read from its last ``PROBE_REPORT=`` line; absent means the probe did not run."""
    lines = [line for line in output.splitlines() if line.startswith("PROBE_REPORT=")]
    if not lines:
        raise AssertionError(f"the probe printed no report: {output[-500:]!r}")
    return json.loads(lines[-1].removeprefix("PROBE_REPORT="))
