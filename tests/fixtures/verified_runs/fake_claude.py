"""A scripted stand-in for the `claude` CLI in stream-json mode, driven by a scenario file.

Usage: python fake_claude.py <scenario.json> [the real CLI's own arguments, which are recorded and otherwise ignored]

It prints the same line shapes the recorded 2.1.330 sessions show, waits for the host's `control_response` where a
scenario asks it to, and writes files where a scenario says the provider would. It exists so the adapter's real
parsing, mediation and stop logic run in a deterministic test; it proves nothing about the real CLI (the install check
does).

Scenario: {"argv_out": path, "prompt_out": path, "init": {...overrides}, "no_init": bool, "steps": [...]}
Steps: {"emit": obj} | {"raw": text} | {"write": {"path": p, "text": t}} | {"sleep": seconds} | {"exit": code}
       | {"request": {"id", "tool", "input"}, "on_allow": [steps], "on_deny": [steps]} | {"result": overrides}
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

SESSION = "00000000-0000-4000-8000-000000000001"


def out(obj) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def read_json_line():
    line = sys.stdin.readline()
    if not line:
        return None
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return {}


def run_steps(steps) -> None:
    for step in steps:
        if "emit" in step:
            out(step["emit"])
        elif "raw" in step:
            sys.stdout.write(step["raw"] + "\n")
            sys.stdout.flush()
        elif "write" in step:
            target = Path(step["write"]["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(step["write"]["text"], encoding="utf-8")
        elif "sleep" in step:
            time.sleep(step["sleep"])
        elif "exit" in step:
            sys.stdout.flush()
            sys.exit(step["exit"])
        elif "request" in step:
            req = step["request"]
            out(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_" + req["id"],
                                "name": req["tool"],
                                "input": req["input"],
                            }
                        ],
                    },
                }
            )
            out(
                {
                    "type": "control_request",
                    "request_id": req["id"],
                    "request": {
                        "subtype": req.get("subtype", "can_use_tool"),
                        "tool_name": req["tool"],
                        "input": req["input"],
                    },
                }
            )
            answer = None
            while answer is None:
                msg = read_json_line()
                if msg is None:
                    sys.exit(3)
                response = msg.get("response") if isinstance(msg, dict) else None
                if (
                    msg.get("type") == "control_response"
                    and isinstance(response, dict)
                    and response.get("request_id") == req["id"]
                ):
                    answer = response
            allowed = (answer.get("response") or {}).get("behavior") == "allow"
            (
                Path(step.get("answer_out", "")).write_text(json.dumps(answer), encoding="utf-8")
                if step.get("answer_out")
                else None
            )
            run_steps(step.get("on_allow", []) if allowed else step.get("on_deny", []))
        elif "result" in step:
            result = {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "done",
                "session_id": SESSION,
                "num_turns": 1,
                "terminal_reason": "completed",
                "total_cost_usd": 0.0021,
                "usage": {
                    "input_tokens": 4,
                    "output_tokens": 144,
                    "cache_read_input_tokens": 47894,
                    "cache_creation_input_tokens": 9705,
                },
                "modelUsage": {"fake-model": {"costUSD": 0.0021, "costBasis": "list"}},
            }
            result.update(step["result"])
            out(result)


def main() -> int:
    scenario = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    if scenario.get("argv_out"):
        Path(scenario["argv_out"]).write_text(json.dumps(sys.argv[2:]), encoding="utf-8")
    prompt = read_json_line()
    if scenario.get("prompt_out"):
        Path(scenario["prompt_out"]).write_text(json.dumps(prompt), encoding="utf-8")
    init = {
        "type": "system",
        "subtype": "init",
        "cwd": str(Path.cwd()),
        "session_id": SESSION,
        "model": "fake-model",
        "permissionMode": "default",
        "claude_code_version": "0.0.0-fake",
        "tools": ["Read", "Edit", "Write", "MultiEdit", "Glob", "Grep"],
        "mcp_servers": [],
    }
    init.update(scenario.get("init", {}))
    if not scenario.get("no_init"):
        out(init)
    run_steps(scenario.get("steps", []))
    # a provider closes its output when its input closes
    while True:
        if read_json_line() is None:
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
