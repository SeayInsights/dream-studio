"""The container a review lane tests in.

WHY LANES RUN CODE. The bench replaced hardcoded seats because a seat could claim
something was wrong without testing it. A lane is only better if it actually tests: the
operator's rule (2026-09-23) is that review lanes "use docker and do a real test, not just
read code". The first live convening of the nine reviewers showed both halves of why --
the findings worth acting on were the ones a reviewer reproduced by running the code, and
a reviewer that mutated the LIVE tree to prove a test could fail nearly got its residue
committed.

WHAT THIS PROVIDES. One image per reviewed commit, and a way to run a command in it:

  - THE IMAGE IS BUILT FROM THE COMMIT, NOT THE WORKING TREE. `git archive <sha>` is the
    build context, so untracked files, local edits and every `studio.db` stay out, and the
    thing tested is exactly the thing that would be pushed. `Dockerfile.runtime-check`
    already gives an isolated HOME and DREAM_STUDIO_HOME with the dev requirements.
  - A RUN HAS NO NETWORK AND NO HOST STATE. `--network none`, `--rm`, nothing mounted. A
    reviewer can mutate, delete or break anything inside and the next run starts clean.

  - OLD IMAGES AND BUILD CACHE ARE PRUNED, ON A RETENTION POLICY. An image is 15-18 GB and
    every reviewed commit is a new one; for eleven days nothing removed any, and on
    2026-12-15 57 images (about 650 GB) plus 390 GB of build cache filled the disk to
    1.1 GB free and crashed the Docker engine. Only the CONTAINER was ever cleaned up
    (`--rm`). Removal cannot happen when a round ends, because the recording door re-runs
    reproductions against the dispatched image AND the previous round's image
    (`resolves_with`); so `build_image` keeps the newest few (`prune_review_images`) and
    requests a cache limit (`prune_build_cache`). Shared layers can remain above that
    limit, so the measured usage is reported. A removed image is rebuilt on demand from
    its reviewed project. Cleanup only ever reports a failure, it never fails a build.

It decides nothing about a change. It is how a verdict gets a reproduction, and how the
recording door re-runs that reproduction instead of trusting a pasted transcript.

By hand: `python -m core.gates.lane_sandbox --prune [--keep N] [--cache-gb N]`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = "Dockerfile.runtime-check"
IMAGE_PREFIX = "ds-review"

log = logging.getLogger(__name__)

#: How many lane images are kept (the one just built included), and how large the Docker
#: build cache may stay after a build. Both are overridable by environment variable.
#: Three covers the current round, the previous round (`resolves_with` re-runs its tests
#: against the old image) and one spare; the cache cap bounds the layers `docker build`
#: leaves behind, which the image removal does not free.
KEEP_IMAGES_ENV = "DS_REVIEW_KEEP_IMAGES"
DEFAULT_KEEP_IMAGES = 3
BUILD_CACHE_GB_ENV = "DS_REVIEW_BUILD_CACHE_GB"
DEFAULT_BUILD_CACHE_GB = 20
CLEANUP_TIMEOUT_S = 600

#: A reproduction is a test, not a suite run. Ten minutes is generous for one and bounds
#: the door, which re-runs every reproduction a submission carries.
RUN_TIMEOUT_S = 600
BUILD_TIMEOUT_S = 1800

#: What is kept of a run's output. The hash covers all of it; the tail is for a reader.
OUTPUT_TAIL_CHARS = 4000


def docker_available() -> tuple[bool, str]:
    """Whether a container can be run right now, and if not, why.

    The caller REFUSES on False. There is no fallback to reading: a lane that cannot run
    is a lane that has not been answered, and treating "Docker was down" as "nothing was
    found" is the silent-default shape the bench exists to catch.
    """
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except FileNotFoundError:
        return False, "`docker` is not on PATH"
    except subprocess.SubprocessError as exc:
        return False, f"`docker info` did not answer: {exc}"
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, (
            "the Docker engine is not running"
            + (f" ({detail[-1]})" if detail else "")
            + ". Start Docker Desktop and retry."
        )
    return True, f"docker engine {proc.stdout.strip()}"


def resolve_sha(ref: str = "HEAD", *, repo_root: Path = REPO_ROOT) -> str:
    """The full commit a review is about. Raises when the ref does not name one."""
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"{ref!r} does not name a commit: {proc.stderr.strip()}")
    return proc.stdout.strip()


def image_tag(sha: str) -> str:
    return f"{IMAGE_PREFIX}:{sha[:12]}"


def _image_exists(tag: str) -> bool:
    proc = subprocess.run(["docker", "image", "inspect", tag], capture_output=True)
    return proc.returncode == 0


def _env_int(name: str, default: int) -> int:
    """A non-negative integer from the environment; the default when unset or not one."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("%s=%r is not an integer; using %d", name, raw, default)
        return default
    if value < 0:
        log.warning("%s=%d is negative; using %d", name, value, default)
        return default
    return value


def _created_at(value: str) -> datetime:
    """A Docker `Created` stamp (RFC 3339 with up to nanoseconds) as an aware datetime.

    One that does not parse sorts as the NEWEST, so it is kept: an image whose age cannot
    be read is never the one removed for being old.
    """
    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})", value.strip()
    )
    if match is None:
        return datetime.max.replace(tzinfo=UTC)
    base, fraction, zone = match.groups()
    micro = (fraction or "")[:7]  # the dot and six digits; Python has no nanoseconds
    try:
        return datetime.fromisoformat(f"{base}{micro}{'+00:00' if zone == 'Z' else zone}")
    except ValueError:
        return datetime.max.replace(tzinfo=UTC)


def _docker(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=CLEANUP_TIMEOUT_S,
        check=False,
    )


def _review_images_newest_first() -> list[str]:
    """Every `ds-review:<tag>` image, newest first by when it was created."""
    listed = _docker(["image", "ls", IMAGE_PREFIX, "--format", "{{.Repository}}:{{.Tag}}"])
    if listed.returncode != 0:
        raise RuntimeError((listed.stderr or listed.stdout).strip() or "docker image ls failed")
    tags = sorted(
        {
            line.strip()
            for line in listed.stdout.splitlines()
            if line.strip().startswith(f"{IMAGE_PREFIX}:") and "<none>" not in line
        }
    )
    stamped: list[tuple[datetime, str]] = []
    for tag in tags:
        inspected = _docker(["image", "inspect", "--format", "{{.Created}}", tag])
        if inspected.returncode != 0:
            detail = (inspected.stderr or inspected.stdout).strip()
            raise RuntimeError(f"cannot inspect {tag}: {detail or 'docker image inspect failed'}")
        stamped.append((_created_at(inspected.stdout), tag))
    stamped.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)
    return [tag for _created, tag in stamped]


def prune_review_images(*, keep: int | None = None, protect: Iterable[str] = ()) -> dict[str, Any]:
    """Remove all but the newest `keep` lane images. Never raises.

    ONLY `ds-review:*` images are touched: the host's other images and every volume are
    not this module's to remove. NOT FORCED: an image a container is using, or one that
    shares a tag with another repository, is refused by Docker and reported under
    `failed`, never removed over its objection. `protect` tags are kept regardless of age
    (the tag about to be built, say).

    `keep` defaults to $DS_REVIEW_KEEP_IMAGES, else 3. Returns
    `{"removed": [...], "kept": [...], "failed": [{"image", "reason"}], "error": str|None}`.
    """
    keep = _env_int(KEEP_IMAGES_ENV, DEFAULT_KEEP_IMAGES) if keep is None else max(keep, 0)
    protected = set(protect)
    result: dict[str, Any] = {"removed": [], "kept": [], "failed": [], "error": None}
    try:
        images = _review_images_newest_first()
        retained = [tag for tag in images if tag not in protected][:keep]
        keepers = set(retained) | protected
        for tag in images:
            if tag in keepers:
                result["kept"].append(tag)
                continue
            removal = _docker(["rmi", tag])
            if removal.returncode == 0:
                result["removed"].append(tag)
            else:
                reason = (removal.stderr or removal.stdout).strip().splitlines()
                result["failed"].append({"image": tag, "reason": reason[-1] if reason else ""})
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    if result["error"] or result["failed"]:
        log.warning(
            "lane image cleanup was incomplete: %s",
            result["error"] or "; ".join(f"{f['image']}: {f['reason']}" for f in result["failed"]),
        )
    return result


def prune_build_cache(*, max_gb: int | None = None) -> dict[str, Any]:
    """Request a Docker build cache limit and measure what remains. Never raises.

    `docker build` keeps every layer it made, and removing an image does not free them: on
    2026-12-15 the cache was 390 GB. The cache is only a speed-up, but it is the host's one
    cache, not this module's alone, so the prune removes only eligible older entries
    and never `--all`. Shared layers may remain above the requested limit.
    `max_gb` defaults to $DS_REVIEW_BUILD_CACHE_GB, else 20.

    Docker 29 names the flag `--max-used-space`; older engines `--keep-storage`, so the
    old name is tried when the engine does not know the new one.
    """
    max_gb = _env_int(BUILD_CACHE_GB_ENV, DEFAULT_BUILD_CACHE_GB) if max_gb is None else max_gb
    result: dict[str, Any] = {
        "max_gb": max_gb,
        "pruned": False,
        "usage_gb": None,
        "within_limit": None,
        "error": None,
    }
    try:
        for flag in ("--max-used-space", "--keep-storage"):
            proc = _docker(["builder", "prune", "-f", flag, f"{max_gb}GB"])
            if proc.returncode == 0:
                result["pruned"] = True
                result["error"] = None
                measured = _docker(["system", "df", "--format", "{{json .}}"])
                if measured.returncode != 0:
                    result["error"] = (
                        measured.stderr or measured.stdout
                    ).strip() or "cannot measure build cache"
                    break
                try:
                    row = next(
                        json.loads(line)
                        for line in measured.stdout.splitlines()
                        if json.loads(line).get("Type") == "Build Cache"
                    )
                    match = re.fullmatch(r"([\d.]+)\s*(B|kB|MB|GB|TB)", row["Size"])
                    if match is None:
                        raise ValueError(f"unrecognized build cache size: {row['Size']}")
                    amount, unit = match.groups()
                    result["usage_gb"] = (
                        float(amount)
                        * {
                            "B": 1e-9,
                            "kB": 1e-6,
                            "MB": 1e-3,
                            "GB": 1,
                            "TB": 1e3,
                        }[unit]
                    )
                    result["within_limit"] = result["usage_gb"] <= max_gb
                    if not result["within_limit"]:
                        result["error"] = (
                            f"build cache remains {result['usage_gb']:g} GB after prune; "
                            f"target is {max_gb} GB (shared cache may be retained by images)"
                        )
                except (ValueError, KeyError, StopIteration, TypeError) as exc:
                    result["error"] = f"cannot measure build cache: {exc}"
                break
            text = (proc.stderr or proc.stdout).strip()
            result["error"] = text.splitlines()[-1] if text else "docker builder prune failed"
            if "unknown flag" not in text.lower():
                break
    except (OSError, subprocess.SubprocessError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    if result["error"]:
        log.warning("build cache cleanup incomplete: %s", result["error"])
    return result


def build_image(sha: str, *, repo_root: Path = REPO_ROOT) -> str:
    """Build (or reuse) the lane image for one commit and return its tag.

    Reused when it exists: the tag is the commit, and a commit does not change.

    A NEW BUILD CLEANS UP AFTER ITSELF. Before it, images older than the newest
    `$DS_REVIEW_KEEP_IMAGES - 1` are removed, so the disk never has to hold one more than
    the policy allows while building; after it succeeds, cache pruning is attempted. Neither
    can fail the build (see `prune_review_images`, `prune_build_cache`).
    """
    tag = image_tag(sha)
    if _image_exists(tag):
        return tag

    keep = _env_int(KEEP_IMAGES_ENV, DEFAULT_KEEP_IMAGES)
    prune_review_images(keep=max(keep - 1, 0), protect=[tag])

    archive = subprocess.Popen(
        ["git", "archive", "--format=tar", sha],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
    )
    try:
        build = subprocess.run(
            ["docker", "build", "-q", "-f", DOCKERFILE, "-t", tag, "-"],
            stdin=archive.stdout,
            capture_output=True,
            timeout=BUILD_TIMEOUT_S,
        )
    finally:
        if archive.stdout is not None:
            archive.stdout.close()
        archive.wait()
    if archive.returncode != 0:
        raise RuntimeError(f"`git archive {sha[:12]}` failed (exit {archive.returncode})")
    if build.returncode != 0:
        detail = build.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError(f"building {tag} failed: {detail[-1] if detail else 'no error text'}")
    prune_build_cache()
    return tag


def run_in_lane(
    image: str,
    command: str,
    *,
    timeout: int = RUN_TIMEOUT_S,
    repo_root: Path | None = None,
    sha: str | None = None,
) -> dict[str, Any]:
    """Run one shell command in a fresh container from the lane image.

    Returns ``{command, exit_code, timed_out, output_sha256, output_tail}``. A timeout is
    reported as its own state with exit_code None, never as a pass or a fail: a command
    that did not finish has not answered either way.
    """
    if repo_root is not None and image.startswith(f"{IMAGE_PREFIX}:") and not _image_exists(image):
        rebuilt = build_image(sha or image.split(":", 1)[1], repo_root=repo_root)
        if rebuilt != image:
            raise RuntimeError(f"rebuilt {rebuilt}, expected dispatched image {image}")
    try:
        proc = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--pull",
                "never",
                "--network",
                "none",
                image,
                "sh",
                "-c",
                command,
            ],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or b"") + (exc.stderr or b"")
        text = out.decode("utf-8", "replace")
        return {
            "command": command,
            "exit_code": None,
            "timed_out": True,
            "output_sha256": hashlib.sha256(out).hexdigest(),
            "output_tail": text[-OUTPUT_TAIL_CHARS:],
        }
    out = (proc.stdout or b"") + (proc.stderr or b"")
    docker_error = proc.returncode == 125 or (
        proc.returncode in (126, 127) and (proc.stderr or b"").lstrip().startswith(b"docker:")
    )
    return {
        "command": command,
        "exit_code": None if docker_error else proc.returncode,
        "timed_out": False,
        "docker_error": docker_error,
        "output_sha256": hashlib.sha256(out).hexdigest(),
        "output_tail": out.decode("utf-8", "replace")[-OUTPUT_TAIL_CHARS:],
    }


def verify_reproduction(
    image: str, reproduction: dict[str, Any], *, runner=run_in_lane
) -> tuple[bool, dict[str, Any] | None, str]:
    """Re-run a reviewer's reproduction and say whether it holds.

    Holds when the command, run fresh, exits with the code the reviewer reported. The exit
    code is the claim: a finding says "this command fails", a pass says "this command
    succeeds". Output is recorded, not compared -- timestamps and paths differ run to run,
    and comparing them would refuse honest reproductions for noise.

    Returns ``(holds, run, reason)``.
    """
    command = str(reproduction.get("command", "") or "").strip()
    if not command:
        return False, None, "the reproduction has no command"
    reported = reproduction.get("exit_code")
    if not isinstance(reported, int) or isinstance(reported, bool):
        return False, None, "the reproduction must report the integer exit_code it saw"

    run = runner(image, command)
    if run.get("timed_out"):
        return False, run, f"re-running it timed out after {RUN_TIMEOUT_S}s"
    if run.get("docker_error"):
        return False, run, "Docker could not run the reproduction"
    if run.get("exit_code") != reported:
        return (
            False,
            run,
            (
                f"re-run exited {run.get('exit_code')}, the reviewer reported {reported} --"
                " the reproduction does not reproduce"
            ),
        )
    return True, run, "reproduced"


def main(argv: list[str] | None = None) -> int:
    """`python -m core.gates.lane_sandbox --prune`: the same cleanup, run by hand.

    For leftovers a killed run never got to clean up. Prints what was removed as JSON and
    exits 1 if any cleanup step reported a problem, so a script can tell.
    """
    parser = argparse.ArgumentParser(prog="python -m core.gates.lane_sandbox")
    parser.add_argument(
        "--prune",
        action="store_true",
        required=True,
        help="remove old ds-review images and cap the Docker build cache",
    )
    parser.add_argument("--keep", type=int, help="images to keep (default: env, else 3)")
    parser.add_argument(
        "--cache-gb", type=int, help="build cache cap in GB (default: env, else 20)"
    )
    args = parser.parse_args(argv)
    if (args.keep is not None and args.keep < 0) or (
        args.cache_gb is not None and args.cache_gb < 0
    ):
        parser.error("--keep and --cache-gb cannot be negative")

    images = prune_review_images(keep=args.keep)
    cache = prune_build_cache(max_gb=args.cache_gb)
    print(json.dumps({"images": images, "build_cache": cache}, indent=2))
    return 1 if images["error"] or images["failed"] or cache["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
