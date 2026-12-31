"""kernel_dependencies (module core.gates.kernel_dependencies): main() exits 1 on a violation.

The policy tests call ``evaluate()`` on data. The push runs ``main()``, which also reads the
policy, the Rust sources and the workflow and turns the problems into an exit status. Two inputs
are stood in for: the closure cargo would report (the policy's own closure plus one crate it does
not list, the shipped binary's closure, with the workspace members the policy pins) and the path of the source checker, which is
the real ds-kernel-scan built once per session from a copy of rust/. Every decision after them is
the real code. The test first runs the same input without the extra crate and requires 0, so the 1
is caused by the plant.
"""

from __future__ import annotations

import pytest

from core.gates import kernel_dependencies as kd


@pytest.fixture
def cargo_reports(monkeypatch, scanner):
    """``cargo_reports(extra_crate)``: what the closure holds; the extra one is not on the list."""
    policy = kd.load_policy()

    def install(extra: tuple[str, str] | None):
        observed = {}
        for crate, entry in policy["crates"].items():
            pins, bad = kd.parse_pins(entry)
            assert not bad
            other, bad_other = kd.parse_pins(entry, "other_targets")
            assert not bad_other
            everywhere = {n: set(v) for n, v in pins.items()}
            for name, versions in other.items():
                everywhere.setdefault(name, set()).update(versions)
            observed[crate] = {
                "third_party": set(pins),
                "versions": {n: set(v) for n, v in pins.items()},
                "sources": {},
                "direct_third_party": set(entry["direct"]),
                "direct_workspace": set(entry["workspace"]),
                "workspace_closure": set(entry.get("workspace_closure") or []),
                "every_target": {
                    "third_party": set(everywhere),
                    "versions": everywhere,
                    "sources": {},
                    "direct_third_party": set(entry["direct"]),
                    "direct_workspace": set(entry["workspace"]),
                    "workspace_closure": set(entry.get("workspace_closure") or []),
                },
            }
        # The shipped binary's closure: every local crate the policy scans or names.
        local = {c for c, e in policy["crates"].items() if e.get("role") != "tool"}
        local |= set(policy.get("unscanned") or {})
        for root in policy.get("shipped") or []:
            closure = {"workspace_closure": local - {root}}
            observed[root] = {**closure, "every_target": dict(closure)}
        if extra is not None:
            seen = observed["ds-store"]
            seen["third_party"].add(extra[0])
            seen["versions"].setdefault(extra[0], set()).add(extra[1])
            seen["direct_third_party"].add(extra[0])
        monkeypatch.setattr(kd, "find_cargo", lambda: "cargo")
        monkeypatch.setattr(kd, "scanner_binary", lambda *a, **k: scanner)
        members = {name: kd.REPO_ROOT / "rust" / name for name in policy["workspace_members"]}
        monkeypatch.setattr(kd, "workspace_members", lambda *a, **k: members)
        monkeypatch.setattr(kd, "local_packages", lambda *a, **k: list(members.items()))
        monkeypatch.setattr(kd, "observe", lambda *a, **k: observed)

    return install


def test_a_dependency_missing_from_the_allow_list_makes_main_return_1(cargo_reports, capsys):
    # The policy's own closure passes, so the exit status below is caused by the plant alone.
    cargo_reports(None)
    assert kd.main([]) == 0, capsys.readouterr().err
    capsys.readouterr()

    cargo_reports(("planted-crate", "1.0.0"))

    assert kd.main([]) == 1

    err = capsys.readouterr().err
    assert "planted-crate" in err
    assert "ds-store" in err
