"""Run the close-time git and symptom questions through the Python code and print the answers.

The reference for `rust/ds-doors/tests/probe_parity.rs` and `symptom_parity.rs` (recorded into
`tests/golden/` by `rust/tools/regen-golden.sh`). One scenario is one fresh home: a database
bootstrapped by the caller and a work root holding the git repositories the scenario builds.

argv: scenario.json home work_root

The steps are the ones `door_reference.py` runs (`sql`, `write`, `git`), and a `door` step asks a
question instead of changing anything:

  {"kind": "door", "name": "probe", "wo": id, "repo": rel, "rev": spec | "sha": text,
   "title": text}
      `wo_commits_after(sha, resolve_project_root(wo, db), wo, title)`, with `sha` the literal text
      or `git rev-parse <rev>` run in `repo`. Prints `{"commits": [...] | null}`.

  {"kind": "door", "name": "symptom", "op": "check" | "has" | "detail", "symptom": text,
   "wo": id, "root": rel, "title": text, "db": rel}
      `_check_originating_symptom` -> `{"reason": text | null}`,
      `symptom_has_executable_check` -> `{"has": bool}`,
      `symptom_check_detail` -> `{"details": [...]}`. `db` names another authority (under the work
      root) than the scenario's own.

`symptom_check_detail` adds `diff_related` from a diff the Rust port does not rebuild (see
`ds-doors/src/symptom.rs`). When Python found one (`diff_related` is not null in any entry) the
door prints `{"refused": true}` instead, which is what the port is required to answer, and the
step's `python_diff_related` lists the values Python computed so a test can tell the answer was
a real True or False.

The output is `{"steps": [{"docs": [...], "stderr": [], "code": 0}]}` with the work root
replaced by `<ROOT>` everywhere it appears.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

scenario_file, home_arg, root_arg = sys.argv[1], sys.argv[2], sys.argv[3]
HOME = Path(home_arg)
ROOT = Path(root_arg)
DB = HOME / "state" / "studio.db"

os.environ["DREAM_STUDIO_HOME"] = str(HOME)
os.environ["DS_SPOOL_ROOT"] = str(HOME / "events")
os.environ["DREAM_STUDIO_DB_PATH"] = str(DB)
os.environ["LC_ALL"] = "C"
os.environ.pop("CLAUDE_CODE", None)
os.environ["GIT_TERMINAL_PROMPT"] = "0"

sys.path.insert(
    0, str(Path(__file__).resolve().parents[3]) if "__file__" in globals() else os.getcwd()
)


def _norm_text(text: str) -> str:
    # Text that went through JSON more than once doubles every backslash each time.
    variants = {str(ROOT), str(ROOT).replace("\\", "/")}
    variants |= {str(ROOT).replace("\\", "\\" * (1 << n)) for n in range(1, 5)}
    for v in sorted(variants, key=len, reverse=True):
        text = text.replace(v, "<ROOT>")
    # The separator after the root is the platform's; a recorded fixture must not be.
    for n in (16, 8, 4, 2, 1):
        text = text.replace("<ROOT>" + "\\" * n, "<ROOT>/")
    return text


def _norm(value):
    if isinstance(value, str):
        return _norm_text(value)
    if isinstance(value, list):
        return [_norm(v) for v in value]
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    return value


_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_AUTHOR_DATE": "2030-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2030-01-01T00:00:00+0000",
}


def _git(step):
    (ROOT / step.get("cwd", ".")).mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *step["args"]],
        cwd=ROOT / step.get("cwd", "."),
        env={**os.environ, **_GIT_ENV},
        check=True,
        capture_output=True,
    )


def _probe(step):
    from core.work_orders.artifact_envelope import wo_commits_after
    from core.work_orders.verify_executor import resolve_project_root

    sha = step.get("sha")
    if sha is None:
        done = subprocess.run(
            ["git", "rev-parse", step["rev"]],
            cwd=ROOT / step.get("repo", "src"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        sha = done.stdout.strip()
    commits = wo_commits_after(
        sha, resolve_project_root(step["wo"], DB), step["wo"], step.get("title")
    )
    return [{"commits": commits}], {}


def _symptom(step):
    from core.work_orders import close_gates as cg

    root = ROOT / step["root"] if step.get("root") is not None else None
    db = ROOT / step["db"] if step.get("db") is not None else DB
    op = step["op"]
    if op == "check":
        return [
            {"reason": cg._check_originating_symptom(step["symptom"], db, project_root=root)}
        ], {}
    if op == "has":
        return [{"has": cg.symptom_has_executable_check(step["symptom"])}], {}
    details = cg.symptom_check_detail(
        step["symptom"],
        db,
        work_order_id=step.get("wo"),
        project_root=root,
        title=step.get("title"),
    )
    related = [d["diff_related"] for d in details]
    if any(r is not None for r in related):
        return [{"refused": True}], {"python_diff_related": related}
    return [{"details": details}], {"python_diff_related": related}


def _run(step):
    code, extra = 0, {}
    try:
        if step["name"] == "probe":
            docs, extra = _probe(step)
        elif step["name"] == "symptom":
            docs, extra = _symptom(step)
        else:
            raise SystemExit(f"unknown door {step['name']}")
    except Exception as exc:  # noqa: BLE001 - a traceback is Python's refusal
        docs, code = [], 1
        extra = {"raised": type(exc).__name__}
    return {"docs": _norm(docs), "stderr": [], "code": code, **extra}


def main():
    import sqlite3

    # NATIVE CODE WRITES TO FILE DESCRIPTOR 1; keep the real stdout for the one document.
    sys.stdout.flush()
    real_stdout = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)

    scenario = json.load(open(scenario_file, encoding="utf-8"))
    results = []
    for step in scenario["steps"]:
        kind = step["kind"]
        if kind == "sql":
            conn = sqlite3.connect(DB)
            conn.execute("PRAGMA foreign_keys = ON")
            params = [
                p.replace("{ROOT}", str(ROOT)) if isinstance(p, str) else p
                for p in step.get("params", [])
            ]
            conn.execute(step["sql"], params)
            conn.commit()
            conn.close()
        elif kind == "write":
            path = ROOT / step["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(step["text"].encode("utf-8"))
        elif kind == "git":
            _git(step)
        elif kind == "door":
            results.append(_run(step))
        else:
            raise SystemExit(f"unknown step {kind}")
    real_stdout.write(json.dumps({"steps": results}))
    real_stdout.flush()


main()
