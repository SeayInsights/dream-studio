"""The program that runs INSIDE the probe worker: start the target app, send the planned requests, print one JSON line.

Standard library only, so it runs in the plain check image. It is copied into the worker with its spec and never
imports anything from Dream Studio. The worker has no network but loopback (``--network none``), so the app can only
be reached from here and can reach nothing.

Usage: python probe_runner.py <spec.json>
Spec: {"start": [argv...], "port": int, "ready_path": "/", "ready_timeout_s": number, "request_timeout_s": number,
       "probes": [{"id": str, "method": str, "path": str, "headers": {..}, "body": str|null,
                   "requires_auth": bool, "expect_status": [int...]|null}]}
Output (last stdout line): {"ready": bool, "app_exit": int|null, "app_output_tail": str, "results": [...]}
Each result: {"id", "status": int|null, "error": str|null}. Judging the results is the host's job, not this program's.
"""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import tempfile
import time

_TAIL = 2000


def _request(port: int, probe: dict, timeout: float) -> dict:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        body = probe.get("body")
        connection.request(
            probe.get("method", "GET"),
            probe["path"],
            body=body.encode("utf-8") if isinstance(body, str) else None,
            headers=dict(probe.get("headers") or {}),
        )
        response = connection.getresponse()
        response.read(65536)
        return {"id": probe["id"], "status": response.status, "error": None}
    except (OSError, http.client.HTTPException) as exc:
        return {"id": probe["id"], "status": None, "error": type(exc).__name__}
    finally:
        connection.close()


def _wait_ready(port: int, app: subprocess.Popen, deadline: float) -> bool:
    while time.monotonic() < deadline:
        if app.poll() is not None:
            return False
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return True
        except OSError:
            time.sleep(0.2)
    return False


def main(path: str) -> int:
    with open(path, encoding="utf-8") as handle:
        spec = json.load(handle)
    # The app's output goes to a file, not a pipe nobody reads: a chatty app must not block on a full pipe.
    log = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
    app = subprocess.Popen(
        spec["start"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
    )
    results: list[dict] = []
    ready = _wait_ready(
        int(spec["port"]), app, time.monotonic() + float(spec.get("ready_timeout_s", 20))
    )
    if ready:
        for probe in spec["probes"]:
            results.append(
                _request(int(spec["port"]), probe, float(spec.get("request_timeout_s", 10)))
            )
    exit_code = app.poll()
    if exit_code is None:
        app.kill()
    try:
        app.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    log.flush()
    log.seek(0, 2)
    log.seek(max(0, log.tell() - 4 * _TAIL))
    tail = log.read()[-_TAIL:]
    print(
        json.dumps(
            {"ready": ready, "app_exit": exit_code, "app_output_tail": tail, "results": results}
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
