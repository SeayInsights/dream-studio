"""The harness asks each applicable review question without reviewer seats."""

import pytest

from core.gates.review_policy import (
    answer_failures,
    load_checks,
    main,
    prompt_block,
    select_checks,
    select_checks_for_paths,
)


def test_policy_preserves_questions_without_agent_assignments():
    checks = load_checks()
    assert len(checks) == 31
    assert all(check.get("question") for check in checks)
    assert all("seat" not in check and "model" not in check for check in checks)


def test_unknown_diff_uses_full_policy_and_scoped_diff_keeps_global_checks():
    checks = load_checks()
    assert select_checks("", checks=checks) == checks
    selected = select_checks("diff --git a/core/gates/x.py b/core/gates/x.py\n", checks=checks)
    assert selected
    assert len(selected) < len(checks)
    global_ids = {check["id"] for check in checks if not check.get("scope")}
    assert global_ids <= {check["id"] for check in selected}


def test_quoted_diff_path_selects_scoped_checks():
    checks = [
        {"id": "plain", "scope": ["core/gates/**"]},
        {"id": "quoted", "scope": ["docs/design notes/**"]},
    ]
    diff = (
        "diff --git a/core/gates/x.py b/core/gates/x.py\n"
        'diff --git "a/docs/design notes/plan.md" "b/docs/design notes/plan.md"\n'
    )
    assert {check["id"] for check in select_checks(diff, checks=checks)} == {"plain", "quoted"}
    assert {
        check["id"]
        for check in select_checks_for_paths(
            {"core/gates/x.py", "docs/design notes/plan.md"}, checks=checks
        )
    } == {"plain", "quoted"}


def test_rename_selects_checks_for_source_and_destination():
    checks = [
        {"id": "old", "scope": ["core/gates/**"]},
        {"id": "new", "scope": ["docs/**"]},
    ]
    selected = select_checks("diff --git a/core/gates/old.py b/docs/new.py\n", checks=checks)
    assert {check["id"] for check in selected} == {"old", "new"}


def test_recursive_python_scope_includes_root_file():
    checks = [{"id": "python", "scope": ["**/*.py"]}]
    assert select_checks("diff --git a/main.py b/main.py\n", checks=checks) == checks


def test_truncated_diff_header_widens_selection_and_logs(caplog):
    checks = [
        {"id": "first", "scope": ["core/**"]},
        {"id": "second", "scope": ["docs/**"]},
    ]
    diff = "diff --git a/core/a.py b/core/a.py\ndiff --gi"
    assert select_checks(diff, checks=checks) == checks
    assert "truncated diff header" in caplog.text


def test_truncated_header_prefix_widens_selection(caplog):
    checks = [
        {"id": "first", "scope": ["core/**"]},
        {"id": "second", "scope": ["docs/**"]},
    ]
    diff = "diff --git a/core/a.py b/core/a.py\ndi"
    assert select_checks(diff, checks=checks) == checks
    assert "truncated diff header" in caplog.text


def test_unknown_policy_version_is_rejected(tmp_path):
    policy = tmp_path / "checks.yaml"
    policy.write_text("version: 2\nchecks:\n- id: one\n  question: Why?\n  judgment: true\n")
    with pytest.raises(ValueError, match="unsupported review policy version"):
        load_checks(policy)


def test_non_mapping_check_blocks_cleanly(tmp_path):
    policy = tmp_path / "checks.yaml"
    policy.write_text("version: 1\nrequired_count: 1\nchecks:\n- null\n")
    with pytest.raises(ValueError, match="non-mapping check"):
        load_checks(policy)


def test_partial_policy_cannot_validate(tmp_path):
    policy = tmp_path / "checks.yaml"
    policy.write_text(
        "version: 1\nrequired_count: 31\nchecks:\n"
        "- id: one\n  question: Is it safe?\n  judgment: true\n"
    )
    with pytest.raises(ValueError, match="check count"):
        load_checks(policy)


@pytest.mark.parametrize("method", ["detector: ''", "eval: null", "judgment: false"])
def test_empty_method_is_rejected(tmp_path, method):
    policy = tmp_path / "checks.yaml"
    policy.write_text(
        "version: 1\nrequired_count: 1\nchecks:\n"
        f"- id: one\n  question: Is it safe?\n  {method}\n"
    )
    with pytest.raises(ValueError, match="method"):
        load_checks(policy)


def test_review_policy_refuses_reviewer_assignment(tmp_path):
    policy = tmp_path / "checks.yaml"
    policy.write_text(
        "version: 1\nrequired_count: 1\nchecks:\n"
        "- id: one\n  question: Is it safe?\n  judgment: true\n  seat: someone\n"
    )
    with pytest.raises(ValueError, match="assigns a reviewer"):
        load_checks(policy)


def test_a_missing_or_unevidenced_answer_blocks_the_review():
    checks = [{"id": "one"}, {"id": "two"}]
    answers = [{"id": "one", "verdict": "pass", "evidence": "a.py:5"}]
    assert answer_failures(checks, answers) == ["review check unanswered: two"]
    answers.append({"id": "two", "verdict": "pass", "evidence": ""})
    assert any("no evidenced pass" in reason for reason in answer_failures(checks, answers))


def test_required_review_methods_need_structured_evidence():
    checks = [
        {
            "id": "method",
            "method_requirements": [
                "enumerate_paired_sites",
                "prove_the_break",
                "fetch_authoritative_docs",
                "verify_cited_records",
            ],
        }
    ]
    answer = {"id": "method", "verdict": "pass", "evidence": "source.py:12"}
    failures = answer_failures(checks, [answer])
    assert len(failures) == 4
    answer.update(
        {
            "paired_sites": ["source.py:12", "consumer.py:31"],
            "counterfactual": {
                "command": "pytest tests/test_regression.py::test_regression",
                "exit_code": 1,
                "mutation": {
                    "path": "subject.py",
                    "old_text": "return True",
                    "new_text": "return False",
                },
            },
            "docs_consulted": [
                {
                    "url": "https://docs.python.org/3/library/tarfile.html",
                    "quoted_span": "TarFile objects provide an interface to a tar archive.",
                }
            ],
            "citations_verified": ["https://example.org/spec#section-2"],
        }
    )
    assert answer_failures(checks, [answer]) == []
    answer["counterfactual"]["exit_code"] = 0
    assert any("counterfactual" in reason for reason in answer_failures(checks, [answer]))


def test_prompt_names_each_selected_question_and_required_method():
    prompt = prompt_block(
        [
            {
                "id": "one",
                "question": "Does the guard fail?",
                "method_requirements": ["prove_the_break"],
            }
        ]
    )
    assert "one: Does the guard fail?" in prompt
    assert "prove_the_break" in prompt
    assert "review_checks" in prompt


def test_validator_resolves_all_declared_checks(capsys):
    assert main() == 0
    assert "31 checks are declared and resolvable" in capsys.readouterr().out


def test_missing_policy_blocks(monkeypatch, capsys):
    monkeypatch.setattr(
        "core.gates.review_policy.load_checks",
        lambda: (_ for _ in ()).throw(FileNotFoundError("missing policy")),
    )
    assert main() == 1
    assert "review-policy: BLOCKED" in capsys.readouterr().out


def test_detector_validation_does_not_import_repository_code(tmp_path, monkeypatch):
    policy = tmp_path / "canonical" / "policies" / "review_checks.yaml"
    policy.parent.mkdir(parents=True)
    detector = tmp_path / "core" / "gates" / "detector.py"
    detector.parent.mkdir(parents=True)
    marker = tmp_path / "imported.txt"
    detector.write_text(
        "from pathlib import Path\n"
        + f"Path({marker.as_posix()!r}).write_text('executed')\n"
        + "def main():\n    return 0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("core.gates.review_policy.POLICY", policy)
    monkeypatch.setattr(
        "core.gates.review_policy.load_checks",
        lambda: [{"id": "one", "detector": "py -m core.gates.detector"}],
    )
    assert main() == 0
    assert not marker.exists()


def test_validator_refuses_policy_reference_outside_repo(tmp_path, monkeypatch, capsys):
    policy = tmp_path / "repo" / "canonical" / "policies" / "review_checks.yaml"
    policy.parent.mkdir(parents=True)
    outside = tmp_path / "outside.py"
    outside.write_text("def test_one(): pass\n", encoding="utf-8")
    monkeypatch.setattr("core.gates.review_policy.POLICY", policy)
    monkeypatch.setattr(
        "core.gates.review_policy.load_checks",
        lambda: [{"id": "one", "eval": "../outside.py"}],
    )
    assert main() == 1
    assert "review-policy: BLOCKED" in capsys.readouterr().out
