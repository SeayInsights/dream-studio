"""Versioned HTTP interface over the existing verified-run engine.

The API owns no authority database. It reads run records and asks the engine
to start, approve, or promote; the caller never gets a path to write authority.
"""

from __future__ import annotations

import re
import math
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.concurrency import run_in_threadpool

from core.config.paths import home_dir
from core.verified_runs.evidence import EvidenceTampered, read_record
from core.verified_runs.isolation import IsolationError
from core.verified_runs.marker import read_marker
from core.verified_runs.owner import OwnerActionRefused, approve_exception, promote_recorded
from core.verified_runs.review import build_view
from core.verified_runs.runtime_defaults import DEFAULT_ISOLATION_BACKEND
from integrations.mcp import auth
from interfaces.cli.commands.verified_run import capabilities

API_VERSION = 1
_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HEAD = re.compile(r"^[a-f0-9]{64}$")


def _reply(
    data: Any = None,
    *,
    status: int = 200,
    code: str | None = None,
    message: str = "",
    meta: dict[str, Any] | None = None,
) -> JSONResponse:
    error = {"code": code, "message": message} if code else None
    content: dict[str, Any] = {
        "api_version": API_VERSION,
        "ok": error is None,
        "data": data if error is None else None,
        "error": error,
    }
    if meta is not None:
        content["meta"] = (
            meta  # added beside the version-1 fields, so a caller that ignores it is unaffected
        )
    return JSONResponse(status_code=status, content=content)


def _identity(request: Request, scope: str, studio_home: Path | None):
    found = auth.authenticate(request.headers.get("authorization"), dream_studio_home=studio_home)
    if found is None:
        return None, _reply(
            status=401, code="unauthorized", message="a valid bearer token is required"
        )
    if found.capabilities is not None and scope not in found.capabilities:
        return None, _reply(
            status=403, code="capability_denied", message=f"client {found.name!r} lacks {scope}"
        )
    return found, None


def _record(home: Path, run_id: str) -> Path | None:
    if not _RUN_ID.fullmatch(run_id):
        return None
    path = home / "records" / run_id / "evidence.jsonl"
    return path if path.is_file() else None


async def _body(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > 65536:
            return None, _reply(status=413, code="body_too_large", message="body exceeds 64 KiB")
    try:
        body = json.loads(chunks)
    except (ValueError, UnicodeError):
        return None, _reply(status=400, code="invalid_json", message="body is not valid JSON")
    if not isinstance(body, dict):
        return None, _reply(status=422, code="invalid_request", message="body must be an object")
    return body, None


def _start_input(body: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(body, dict):
        return None, "request body must be an object"
    allowed = {
        "repo",
        "request",
        "provider",
        "model",
        "criteria",
        "checks",
        "max_attempts",
        "max_tokens",
        "max_estimated_usd",
        "max_wall_s",
        "attempt_timeout_s",
        "max_tool_calls_per_attempt",
        "check_image",
        "branch",
        "provider_isolation",
        "check_isolation",
        "wsl_distro",
    }
    if set(body) - allowed:
        return None, "unknown start field: " + ", ".join(sorted(set(body) - allowed))
    for name in ("repo", "request", "provider", "model"):
        if not isinstance(body.get(name), str) or not body[name].strip():
            return None, f"{name} must be a nonempty string"
    criteria = body.get("criteria")
    if (
        not isinstance(criteria, list)
        or not criteria
        or not all(isinstance(item, str) and item.strip() for item in criteria)
    ):
        return None, "criteria must list at least one nonempty acceptance criterion"
    checks = body.get("checks", [])
    if not isinstance(checks, list):
        return None, "checks must be a list"
    for item in checks:
        if not isinstance(item, dict) or set(item) != {"id", "argv"}:
            return None, "each check needs only id and argv"
        if not isinstance(item["id"], str) or not item["id"].strip():
            return None, "check id must be nonempty"
        if (
            not isinstance(item["argv"], list)
            or not item["argv"]
            or not all(isinstance(arg, str) and arg for arg in item["argv"])
        ):
            return None, "check argv must be a nonempty string list"
    attempts = body.get("max_attempts", 3)
    if not isinstance(attempts, int) or isinstance(attempts, bool) or not 1 <= attempts <= 10:
        return None, "max_attempts must be an integer from 1 through 10"
    for name, default, ceiling in (
        ("max_tokens", 20000, 200000),
        ("max_tool_calls_per_attempt", 100, 1000),
    ):
        value = body.get(name, default)
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= ceiling:
            return None, f"{name} must be an integer from 1 through {ceiling}"
    for name, default, ceiling in (
        ("max_estimated_usd", 2.0, 100.0),
        ("max_wall_s", 1200.0, 3600.0),
        ("attempt_timeout_s", 300.0, 900.0),
    ):
        value = body.get(name, default)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0 < value <= ceiling
        ):
            return None, f"{name} must be a finite number above zero and at most {ceiling:g}"
    image = body.get("check_image")
    if image is not None and (not isinstance(image, str) or not image.strip()):
        return None, "check_image must be a nonempty string"
    branch = body.get("branch")
    if branch is not None and (not isinstance(branch, str) or not branch.strip()):
        return None, "branch must be a nonempty string"
    provider_isolation = body.get("provider_isolation", DEFAULT_ISOLATION_BACKEND)
    if not isinstance(provider_isolation, str) or provider_isolation not in {"docker", "wsl"}:
        return None, "provider_isolation must be docker or wsl"
    check_isolation = body.get("check_isolation", DEFAULT_ISOLATION_BACKEND)
    if not isinstance(check_isolation, str) or check_isolation not in {"docker", "wsl"}:
        return None, "check_isolation must be docker or wsl"
    if check_isolation == "wsl" and image is not None:
        return None, "a Docker check image cannot be used with WSL checks"
    distro = body.get("wsl_distro", "Ubuntu")
    if not isinstance(distro, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", distro):
        return None, "wsl_distro must be a simple distro name"
    return body, None


def _owner_input(body: dict[str, Any], *, approval: bool) -> str | None:
    allowed = {"confirmed", "anchor", "gate"} if approval else {"confirmed", "anchor"}
    if set(body) - allowed or not isinstance(body.get("confirmed"), bool):
        return "owner request has an unknown field or lacks a boolean confirmed value"
    anchor = body.get("anchor")
    if anchor is not None and (not isinstance(anchor, str) or not _HEAD.fullmatch(anchor)):
        return "anchor must be a 64-character record head hash"
    if approval and (not isinstance(body.get("gate"), str) or not body["gate"].strip()):
        return "gate must be a nonempty string"
    return None


def build_app(*, dream_studio_home: Path | None = None) -> FastAPI:
    app = FastAPI(
        title="Dream Studio Verified Run API",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    resolved_home = dream_studio_home or home_dir()
    run_home = resolved_home / "verified-runs"

    @app.exception_handler(RequestValidationError)
    async def invalid_parameters(_request: Request, _exc: RequestValidationError):
        return _reply(status=422, code="invalid_request", message="request parameters are invalid")

    @app.exception_handler(StarletteHTTPException)
    async def missing_route(_request: Request, exc: StarletteHTTPException):
        return _reply(
            status=exc.status_code,
            code="not_found" if exc.status_code == 404 else "http_error",
            message="route not found" if exc.status_code == 404 else str(exc.detail),
        )

    @app.get("/health")
    def health():
        return {"status": "healthy", "server": "dream-studio-verified-run"}

    @app.get("/api/v1/capabilities")
    def get_capabilities(request: Request):
        _who, denied = _identity(request, "verified_run:read", resolved_home)
        if denied is not None:
            return denied
        return _reply({"api_version": API_VERSION, **capabilities()})

    @app.get("/api/v1/runs")
    def list_runs(request: Request, cursor: int = 0, limit: int = 100):
        _who, denied = _identity(request, "verified_run:read", resolved_home)
        if denied is not None:
            return denied
        records = sorted((run_home / "records").glob("*/evidence.jsonl"))
        if cursor < 0 or not 1 <= limit <= 1000:
            return _reply(
                status=422, code="invalid_cursor", message="cursor or limit is out of range"
            )
        end = min(cursor + limit, len(records))
        rows = []
        for path in records[cursor:end]:
            record = read_record(path)
            view = build_view(record)
            verdict = view.sections.get("verdict")
            rows.append(
                {
                    "run_id": path.parent.name,
                    "record": view.run_status,
                    "verdict": verdict.get("outcome") if verdict else None,
                    "request": view.request[:80],
                }
            )
        # Where the next page starts, or none: a list that stops at the page size says so instead of looking complete.
        return _reply(
            rows,
            meta={
                "total": len(records),
                "cursor": cursor,
                "next_cursor": end if end < len(records) else None,
            },
        )

    @app.get("/api/v1/runs/{run_id}")
    def show_run(
        run_id: str, request: Request, cursor: int = 0, limit: int = 100, anchor: str | None = None
    ):
        _who, denied = _identity(request, "verified_run:read", resolved_home)
        if denied is not None:
            return denied
        path = _record(run_home, run_id)
        if path is None:
            return _reply(status=404, code="run_not_found", message="run record not found")
        record = read_record(path, expected_head=anchor)
        if cursor < 0 or cursor > len(record.entries) or not 1 <= limit <= 1000:
            return _reply(
                status=422, code="invalid_cursor", message="cursor or limit is out of range"
            )
        end = min(cursor + limit, len(record.entries))
        view = build_view(record)
        if view.run_status in ("tampered", "unreadable"):
            # Nothing in such a record is evidence, so there is no run data to hand back with a success.
            return _reply(
                status=409,
                code="evidence_tampered" if view.run_status == "tampered" else "record_unreadable",
                message=view.chain,
            )
        return _reply(
            {
                "run_id": run_id,
                "run": view.as_dict(),
                "events": record.entries[cursor:end] if record.status != "tampered" else [],
                "next_cursor": end if record.status != "tampered" else None,
            }
        )

    @app.get("/api/v1/marker")
    def marker(path: str, request: Request):
        _who, denied = _identity(request, "verified_run:read", resolved_home)
        if denied is not None:
            return denied
        try:
            reading = read_marker(Path(path))
        except NotADirectoryError as exc:
            return _reply(status=422, code="invalid_path", message=str(exc))
        return _reply(
            {"status": reading.status, "detail": reading.detail, "marker": reading.marker}
        )

    @app.post("/api/v1/runs")
    async def start_run(request: Request):
        _who, denied = _identity(request, "verified_run:start", resolved_home)
        if denied is not None:
            return denied
        body, body_error = await _body(request)
        if body_error is not None:
            return body_error
        fields, problem = _start_input(body)
        if problem:
            return _reply(status=422, code="invalid_request", message=problem)
        assert fields is not None
        if fields["provider"] != "claude":
            return _reply(
                status=409,
                code="provider_unavailable",
                message=f"provider {fields['provider']!r} has no mediated adapter",
            )
        repo = Path(fields["repo"])
        if not repo.is_dir():
            return _reply(status=422, code="invalid_repo", message="repo is not a directory")
        from core.verified_runs.approvals import OwnerApprovals
        from core.verified_runs.duplicates import Registry
        from core.verified_runs.protected_checks import DEFAULT_IMAGE
        from core.verified_runs.providers.claude_code import ClaudeCodeAdapter
        from core.verified_runs.session import TaskSpec, check_spec, run_verified_task
        from core.verified_runs.task_loop import TaskBudget

        spec = TaskSpec(
            request=fields["request"],
            criteria=fields["criteria"],
            checks=[check_spec(item["id"], item["argv"]) for item in fields.get("checks", [])],
            budget=TaskBudget(
                max_attempts=fields.get("max_attempts", 3),
                max_tokens=fields.get("max_tokens", 20000),
                max_estimated_usd=fields.get("max_estimated_usd", 2.0),
                max_wall_s=fields.get("max_wall_s", 1200.0),
                attempt_timeout_s=fields.get("attempt_timeout_s", 300.0),
                max_tool_calls_per_attempt=fields.get("max_tool_calls_per_attempt", 100),
            ),
            model=fields["model"],
            check_image=fields.get("check_image") or DEFAULT_IMAGE,
            target_branch=fields.get("branch"),
            check_backend=fields.get("check_isolation", DEFAULT_ISOLATION_BACKEND),
            wsl_distro=fields.get("wsl_distro", "Ubuntu"),
        )
        try:
            result = await run_in_threadpool(
                run_verified_task,
                repo,
                run_home,
                spec,
                ClaudeCodeAdapter(
                    isolation_backend=fields.get("provider_isolation", DEFAULT_ISOLATION_BACKEND),
                    wsl_distro=fields.get("wsl_distro", "Ubuntu"),
                ),
                registry=Registry(run_home / "registry.db"),
                owner=OwnerApprovals(run_home),
                promote_on_pass=False,
            )
        except IsolationError as exc:
            return _reply(status=409, code="workspace_unavailable", message=str(exc))
        except EvidenceTampered as exc:
            return _reply(status=409, code="evidence_tampered", message=str(exc))
        return _reply(
            {
                "run_id": result.run_id,
                "head": result.head,
                "run": result.view.as_dict(),
                "verdict": result.verdict.outcome if result.verdict else None,
            }
        )

    @app.post("/api/v1/runs/{run_id}/approve")
    async def approve(run_id: str, request: Request):
        _who, denied = _identity(request, "verified_run:approve", resolved_home)
        if denied is not None:
            return denied
        body, body_error = await _body(request)
        if body_error is not None:
            return body_error
        assert body is not None
        problem = _owner_input(body, approval=True)
        if not _RUN_ID.fullmatch(run_id) or problem:
            return _reply(status=422, code="invalid_request", message=problem or "invalid run id")
        try:
            result = await run_in_threadpool(
                approve_exception,
                run_home,
                run_id,
                body["gate"],
                confirmed=body.get("confirmed") is True,
                anchor=body.get("anchor"),
            )
        except OwnerActionRefused as exc:
            return _reply(status=409, code="owner_action_refused", message=str(exc))
        except EvidenceTampered as exc:
            return _reply(status=409, code="evidence_tampered", message=str(exc))
        return _reply(
            {
                "run_id": run_id,
                "gate": result.gate,
                "created": result.created,
                "issued_at": result.approval.issued_at,
            }
        )

    @app.post("/api/v1/runs/{run_id}/promote")
    async def promote(run_id: str, request: Request):
        _who, denied = _identity(request, "verified_run:promote", resolved_home)
        if denied is not None:
            return denied
        body, body_error = await _body(request)
        if body_error is not None:
            return body_error
        assert body is not None
        problem = _owner_input(body, approval=False)
        if not _RUN_ID.fullmatch(run_id) or problem:
            return _reply(status=422, code="invalid_request", message=problem or "invalid run id")
        try:
            result = await run_in_threadpool(
                promote_recorded,
                run_home,
                run_id,
                confirmed=body.get("confirmed") is True,
                anchor=body.get("anchor"),
            )
        except OwnerActionRefused as exc:
            return _reply(status=409, code="owner_action_refused", message=str(exc))
        except EvidenceTampered as exc:
            return _reply(status=409, code="evidence_tampered", message=str(exc))
        return _reply(
            {
                "run_id": run_id,
                "commit": result.commit,
                "outcome": result.outcome,
                "waived": result.waived,
                "head": result.head,
            }
        )

    return app
