//! Parity between Python's `wo_commits_after(sha, resolve_project_root(wo, db), wo, title)` and
//! [`ds_doors::probe::GitProbe`], on real git repositories each side builds with a fixed identity
//! and fixed dates (so the same messages give the same hashes).
//!
//! A scenario seeds projects and work orders, builds repositories, and asks the probe a series of
//! questions; the answers (the hashes, or `null` for "git could not say") are compared with what
//! Python answered when the fixture was recorded (`rust/tools/regen-golden.sh`; see `ds-golden`).

mod common;

use common::{
    check_reads, git_step, repo_steps, rev_parse, seed_project, seed_work_order, write_step,
    DoorRun, Home,
};
use ds_authority::close_review::CommitProbe;
use ds_doors::probe::{commits_after, GitProbe};
use ds_doors::{DoorError, Env};
use serde_json::{json, Value};

const WO: &str = "5a1b2c3d-1111-4222-8333-444455556666";

fn door(env: &Env, h: &Home, step: &Value) -> Result<DoorRun, DoorError> {
    assert_eq!(step["name"], "probe");
    let sha = match step["sha"].as_str() {
        Some(sha) => sha.to_string(),
        None => rev_parse(
            &h.root,
            step["repo"].as_str().unwrap_or("src"),
            step["rev"].as_str().unwrap(),
        ),
    };
    let probe = GitProbe { db: &env.db };
    let commits =
        probe.wo_commits_after(&sha, step["wo"].as_str().unwrap(), step["title"].as_str());
    Ok((vec![json!({ "commits": commits })], vec![], 0))
}

fn ask(wo: &str, repo: &str, rev: &str, title: Option<&str>) -> Value {
    json!({"kind": "door", "name": "probe", "at": "2030-01-01T00:00:00+00:00",
           "wo": wo, "repo": repo, "rev": rev, "title": title})
}

fn ask_sha(wo: &str, sha: &str, title: Option<&str>) -> Value {
    json!({"kind": "door", "name": "probe", "at": "2030-01-01T00:00:00+00:00",
           "wo": wo, "sha": sha, "title": title})
}

fn scenario(steps: Vec<Vec<Value>>) -> Value {
    json!({ "steps": steps.into_iter().flatten().collect::<Vec<_>>() })
}

/// The commits each pattern finds: the full id, the short id, the trailer, the title token, a
/// commit that matches several (listed once, where it was first seen), and a probe from HEAD.
#[test]
fn each_pattern_and_the_dedup_of_commits_found_by_more_than_one() {
    let title = "WO-DEBT-I - the thing";
    let messages = [
        "initial".to_string(),
        format!("fix the parser\n\nWork-Order: {WO}"),
        "unrelated change".to_string(),
        "mentions 5a1b2c3d only by its short id".to_string(),
        "WO-DEBT-I follow up".to_string(),
        format!("both {WO} and 5a1b2c3d"),
        "another unrelated change".to_string(),
        // Seven characters of the id and no more: not the short id.
        "5a1b2c3x is some other id".to_string(),
    ];
    let refs: Vec<&str> = messages.iter().map(String::as_str).collect();
    // A commit that is not an ancestor of HEAD: the range is `sha..HEAD`, not the symmetric
    // difference, so the side branch's own commit (which names the work order) is not counted.
    let side = vec![
        git_step("src", &["checkout", "-q", "-b", "side", "HEAD~4"]),
        write_step("src/g.txt", "side\n"),
        git_step("src", &["add", "-A"]),
        git_step(
            "src",
            &["commit", "-q", "-m", &format!("side work on {WO}")],
        ),
        git_step("src", &["checkout", "-q", "-"]),
    ];
    let mut asks = vec![ask(WO, "src", "side", None)];
    for rev in ["HEAD~7", "HEAD~5", "HEAD~4", "HEAD~3", "HEAD~2", "HEAD"] {
        asks.push(ask(WO, "src", rev, None));
        asks.push(ask(WO, "src", rev, Some(title)));
    }
    let want = check_reads(
        "probe_patterns",
        &scenario(vec![
            seed_project("p1", Some("{ROOT}/src")),
            vec![seed_work_order(WO, "p1", title)],
            repo_steps("src", &refs),
            side,
            asks,
        ]),
        door,
    );
    let answers: Vec<&Value> = want.iter().map(|s| &s["docs"][0]["commits"]).collect();
    // Not vacuous: some probes found commits (and a title-only commit shows only with a title),
    // and the probe from HEAD found none.
    assert!(answers
        .iter()
        .any(|a| a.as_array().is_some_and(|l| l.len() >= 3)));
    assert_eq!(answers[answers.len() - 1], &json!([]));
    // Only the commit on this side of the fork that names the work order, not the side branch's own.
    assert!(answers[0].as_array().is_some_and(|l| l.len() == 1));
    assert_ne!(answers[1], answers[2], "the title token adds a commit");
}

/// A sha git cannot resolve, an empty one, a missing repository: `null`, or an empty list for a
/// range that is empty.
#[test]
fn what_git_cannot_answer_is_null() {
    let zeros = "0".repeat(40);
    let want = check_reads(
        "probe_unknown",
        &scenario(vec![
            seed_project("p1", Some("{ROOT}/src")),
            vec![seed_work_order(WO, "p1", "T - t")],
            repo_steps("src", &["initial", &format!("work {WO}")]),
            vec![
                ask_sha(WO, &zeros, None),
                ask_sha(WO, "no-such-rev", None),
                ask_sha(WO, "--all", None),
                // `..HEAD` is `HEAD..HEAD`: a range that exists and is empty.
                ask_sha(WO, "", None),
                // A work order the authority has never heard of has no repository.
                ask_sha("not-a-work-order", &zeros, None),
                ask(WO, "src", "HEAD~1", None),
            ],
        ]),
        door,
    );
    let answers: Vec<&Value> = want.iter().map(|s| &s["docs"][0]["commits"]).collect();
    assert_eq!(answers[0], &Value::Null);
    assert_eq!(answers[1], &Value::Null);
    assert_eq!(answers[3], &json!([]));
    assert_eq!(answers[4], &Value::Null);
    assert!(answers[5].as_array().is_some_and(|l| l.len() == 1));
}

/// Title tokens: matched as fixed strings, stripped, not repeated when equal to the short id,
/// empty when the title starts with ` - `, and not only ASCII.
#[test]
fn title_tokens_are_fixed_strings_and_stripped() {
    let messages = [
        "initial",
        "a.c* literal",
        "abc",
        "Z\u{fc}rich release",
        "--all flag",
        "spaced out",
    ];
    let mut asks = Vec::new();
    for title in [
        "a.c* - x",
        "Z\u{fc}rich - y",
        "  spaced out  - z",
        "--all - z",
        " - nothing before the separator",
        "5a1b2c3d - the short id again",
        "no separator at all",
        "",
    ] {
        asks.push(ask(WO, "src", "HEAD~5", Some(title)));
    }
    let want = check_reads(
        "probe_titles",
        &scenario(vec![
            seed_project("p1", Some("{ROOT}/src")),
            vec![seed_work_order(WO, "p1", "T")],
            repo_steps("src", &messages),
            asks,
        ]),
        door,
    );
    let counts: Vec<usize> = want
        .iter()
        .map(|s| s["docs"][0]["commits"].as_array().unwrap().len())
        .collect();
    // `a.c*` finds only the commit that holds it, not `abc`; `--all` and a stripped token work.
    assert_eq!(counts, vec![1, 1, 1, 1, 0, 0, 0, 0]);
}

/// Where the root comes from: a repository, a missing directory, no path at all, a directory with
/// no repository, a container holding one repository (that one) and one holding two (neither).
#[test]
fn the_root_is_the_projects_and_unreadable_is_null() {
    let (a, b, c, d, e, f) = (
        "aaaaaaaa-0000-4000-8000-00000000000a",
        "bbbbbbbb-0000-4000-8000-00000000000b",
        "cccccccc-0000-4000-8000-00000000000c",
        "dddddddd-0000-4000-8000-00000000000d",
        "eeeeeeee-0000-4000-8000-00000000000e",
        "ffffffff-0000-4000-8000-00000000000f",
    );
    let zeros = "0".repeat(40);
    let mut steps = Vec::new();
    for (project, id, path) in [
        ("pa", a, Some("{ROOT}/src")),
        ("pb", b, Some("{ROOT}/missing")),
        ("pc", c, None),
        ("pd", d, Some("{ROOT}/plain")),
        ("pe", e, Some("{ROOT}/box")),
        ("pf", f, Some("{ROOT}/two")),
    ] {
        steps.extend(seed_project(project, path));
        steps.push(seed_work_order(id, project, "T"));
    }
    steps.extend(repo_steps("src", &["initial", &format!("work on {a}")]));
    steps.push(write_step("plain/x.txt", "no repository here\n"));
    steps.extend(repo_steps("box/one", &["initial", &format!("work on {e}")]));
    steps.extend(repo_steps("two/one", &["initial"]));
    steps.extend(repo_steps("two/other", &["initial"]));
    steps.extend([
        ask(a, "src", "HEAD~1", None),
        ask_sha(b, &zeros, None),
        ask_sha(c, &zeros, None),
        ask_sha(d, &zeros, None),
        ask(e, "box/one", "HEAD~1", None),
        ask_sha(f, &zeros, None),
    ]);
    let want = check_reads("probe_roots", &scenario(vec![steps]), door);
    let answers: Vec<&Value> = want.iter().map(|s| &s["docs"][0]["commits"]).collect();
    assert!(answers[0].as_array().is_some_and(|l| l.len() == 1));
    assert_eq!(&answers[1..4], &[&Value::Null, &Value::Null, &Value::Null]);
    assert!(
        answers[4].as_array().is_some_and(|l| l.len() == 1),
        "a container holding one repository resolves to it"
    );
    assert_eq!(answers[5], &Value::Null);
}

/// No project root is no answer: git is not asked from wherever the process happens to be.
#[test]
fn without_a_root_git_is_not_asked() {
    assert_eq!(commits_after("HEAD", None, WO, None), None);
}
