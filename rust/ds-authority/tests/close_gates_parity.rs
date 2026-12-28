//! Parity between the Python close-gate preview and `ds_authority::close_gates`.
//!
//! One head-schema database is seeded with a few hundred work orders chosen so that every
//! gate, every branch of every failure sentence and every not-run note is reached. Python's
//! `_preview_without_running_checks(read_planning_dir=False)` and the port each evaluate every
//! work order, and the two results are compared whole: the metadata, each gate's status,
//! failures and not-run notes, the verdict and the key order. `_check_tasks_done` is compared
//! the same way. Three more databases (no artifact table, no acceptance-criteria column, no
//! design-brief table) check what each gate does when its data is not there.
//! Skipped, with a message, when no Python 3.11+ that can import `core` is found.

mod common;

use std::path::Path;

use ds_authority::artifacts::{wrap, Provenance};
use ds_authority::close_gates::{
    check_tasks_done, preview_close_gates, read_wo_tasks, structure_violations, PreviewOptions,
};
use rusqlite::{params, Connection};
use serde_json::{json, Value};

const OLD: &str = "2026-01-15T10:00:00+00:00";
const MID: &str = "2026-08-10T10:00:00+00:00";
const NEW: &str = "2026-12-01T10:00:00+00:00";

const PY_BOOTSTRAP: &str = "import sys; from pathlib import Path; \
    from core.config.sqlite_bootstrap import bootstrap_database; \
    bootstrap_database(Path(sys.argv[1]))";

const PY_GATES: &str = r#"
import json, sqlite3, sys
from pathlib import Path
from core.config.database import read_only_authority
from core.work_orders import close_main as cm
from core.work_orders import close_gates as cg
from core.work_orders.type_registry import design_brief_staling_types

db = Path(sys.argv[1])
ids = json.loads(sys.argv[2])
out = {"staling": list(design_brief_staling_types()), "results": {}, "tasks_done": {}, "tasks": {}}
for i in ids:
    try:
        with read_only_authority():
            out["results"][i] = cm._preview_without_running_checks(
                work_order_id=i, db_path=db, planning_root=Path("/nonexistent"),
                read_planning_dir=False)
    except Exception as e:
        out["results"][i] = {"__error__": type(e).__name__}
    conn = sqlite3.connect(str(db))
    try:
        out["tasks"][i] = cg._read_wo_tasks(conn, i)
    except Exception as e:
        out["tasks"][i] = {"__error__": type(e).__name__}
    try:
        out["tasks_done"][i] = cg._check_tasks_done(conn, i)
    except Exception as e:
        out["tasks_done"][i] = {"__error__": type(e).__name__}
    finally:
        conn.close()
sys.stdout.reconfigure(encoding="utf-8")
print(json.dumps(out))
"#;

struct Db {
    conn: Connection,
}

impl Db {
    fn new(path: &Path) -> Db {
        let conn = Connection::open(path).unwrap();
        conn.pragma_update(None, "foreign_keys", "OFF").unwrap();
        Db { conn }
    }

    #[allow(clippy::too_many_arguments)]
    fn wo(
        &self,
        id: &str,
        ty: Option<&str>,
        status: &str,
        created: Option<&str>,
        project: Option<&str>,
        milestone: Option<&str>,
        title: &str,
        symptom: Option<&str>,
    ) {
        self.conn
            .execute(
                "INSERT INTO business_work_orders (work_order_id, project_id, milestone_id, title, \
                 status, created_at, work_order_type, originating_symptom) \
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                params![id, project, milestone, title, status, created, ty, symptom],
            )
            .unwrap();
    }

    fn closed(&self, id: &str, ty: &str, project: &str, closed_at: &str, title: &str) {
        self.conn
            .execute(
                "INSERT INTO business_work_orders (work_order_id, project_id, title, status, \
                 created_at, closed_at, work_order_type) VALUES (?, ?, ?, 'closed', ?, ?, ?)",
                params![id, project, title, OLD, closed_at, ty],
            )
            .unwrap();
    }

    fn task(&self, wo: &str, n: u32, title: &str, status: &str, ac: Option<&str>) {
        let tid = format!("{wo}-t{n}");
        self.task_with_id(wo, &tid, n, title, status, ac);
    }

    fn task_with_id(
        &self,
        wo: &str,
        tid: &str,
        n: u32,
        title: &str,
        status: &str,
        ac: Option<&str>,
    ) {
        // The column may be absent in a variant database; the insert then omits it.
        let stamp = format!("2026-01-01T00:00:{n:02}Z");
        let has_ac: bool = self
            .conn
            .prepare("PRAGMA table_info(business_tasks)")
            .unwrap()
            .query_map([], |r| r.get::<_, String>(1))
            .unwrap()
            .any(|c| c.unwrap() == "acceptance_criteria");
        if has_ac {
            self.conn
                .execute(
                    "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, \
                     description, status, created_at, updated_at, acceptance_criteria) \
                     VALUES (?, ?, 'p', ?, ?, ?, ?, ?, ?)",
                    params![
                        tid,
                        wo,
                        title,
                        format!("desc of {title}"),
                        status,
                        stamp,
                        stamp,
                        ac
                    ],
                )
                .unwrap();
        } else {
            self.conn
                .execute(
                    "INSERT INTO business_tasks (task_id, work_order_id, project_id, title, \
                     description, status, created_at, updated_at) VALUES (?, ?, 'p', ?, ?, ?, ?, ?)",
                    params![tid, wo, title, format!("desc of {title}"), status, stamp, stamp],
                )
                .unwrap();
        }
    }

    fn art(&self, wo: &str, kind: &str, key: &str, content: &str) {
        // Raw insert: the gates must read whatever is stored, including what no writer makes.
        let _ = self.conn.execute(
            "INSERT INTO business_work_order_artifacts (work_order_id, kind, instance_key, \
             content) VALUES (?, ?, ?, ?)",
            params![wo, kind, key, content],
        );
    }

    fn envelope(&self, wo: &str, kind: &str, key: &str, content: &str, sha: Option<&str>) {
        let text = wrap(
            content,
            &Provenance {
                generator: "ds work-order verify",
                head_commit_sha: sha,
                created_at: "2026-12-01T10:00:00+00:00",
            },
        );
        self.art(wo, kind, key, &text);
    }

    fn brief(&self, id: &str, project: &str, status: &str, created: &str, updated: Option<&str>) {
        self.conn
            .execute(
                "INSERT INTO business_design_briefs (brief_id, project_id, status, created_at, \
                 updated_at) VALUES (?, ?, ?, ?, ?)",
                params![id, project, status, created, updated.unwrap_or("")],
            )
            .unwrap();
    }

    fn config(&self, key: &str, value: &str) {
        self.conn
            .execute(
                "INSERT INTO ds_config (key, value) VALUES (?, ?)",
                params![key, value],
            )
            .unwrap();
    }

    fn created_event(&self, wo: &str, trace: &str) {
        self.conn
            .execute(
                "INSERT INTO business_canonical_events (event_id, event_type, event_timestamp, \
                 trace, work_order_id) VALUES (?, 'work_order.created', ?, ?, ?)",
                params![format!("ev-{wo}"), NEW, trace, wo],
            )
            .unwrap();
    }
}

fn sql_value(v: &rusqlite::types::Value) -> Value {
    match v {
        rusqlite::types::Value::Text(t) => json!(t),
        rusqlite::types::Value::Integer(i) => json!(i),
        rusqlite::types::Value::Null => Value::Null,
        other => panic!("{other:?}"),
    }
}

fn verdict(v: Value) -> String {
    v.to_string()
}

/// Every scenario, seeded into `db`; returns the ids of the work orders to evaluate.
fn seed(db: &Db) -> Vec<String> {
    let mut ids: Vec<String> = Vec::new();
    macro_rules! wo {
        ($id:expr, $ty:expr, $status:expr, $created:expr, $project:expr, $milestone:expr, $title:expr) => {{
            db.wo(
                $id, $ty, $status, $created, $project, $milestone, $title, None,
            );
            ids.push($id.to_string());
        }};
    }

    // ---- design_brief_locked and its currency (ui_page: design_brief_locked | design_critique | anti_slop_passed)
    wo!(
        "brief-none",
        Some("ui_page"),
        "created",
        Some(OLD),
        Some("pn"),
        None,
        "no brief"
    );
    wo!(
        "brief-null-project",
        Some("ui_page"),
        "created",
        Some(OLD),
        None,
        None,
        "no project"
    );
    wo!(
        "brief-locked",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pl"),
        None,
        "locked"
    );
    db.brief(
        "b-l",
        "pl",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    wo!(
        "brief-stale",
        Some("ui_component"),
        "pushed",
        Some(OLD),
        Some("ps"),
        None,
        "stale"
    );
    db.brief(
        "b-s",
        "ps",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.closed(
        "moved-1",
        "saas_feature",
        "ps",
        "2026-04-01T00:00:00Z",
        "It's a \"quoted\" title",
    );
    db.closed(
        "moved-2",
        "ui_page",
        "ps",
        "2026-05-01T00:00:00Z",
        "caf\u{e9} \u{2028} \u{1f600}",
    );
    db.closed(
        "moved-3",
        "documentation",
        "ps",
        "2026-06-01T00:00:00Z",
        "not a staling type",
    );
    db.closed(
        "moved-4",
        "ui_page",
        "ps",
        "2026-02-01T00:00:00Z",
        "closed before the lock",
    );
    wo!(
        "brief-draft-newer",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pd"),
        None,
        "draft is newest"
    );
    db.brief(
        "b-d1",
        "pd",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.brief(
        "b-d2",
        "pd",
        "draft",
        "2026-04-01T00:00:00Z",
        Some("2026-04-02T00:00:00Z"),
    );
    wo!(
        "brief-rnc-later",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pr"),
        None,
        "reviewed no change"
    );
    db.brief(
        "b-r",
        "pr",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.closed("moved-5", "ui_page", "pr", "2026-04-01T00:00:00Z", "moved");
    db.config(
        "runtime.brief_reviewed_no_change.pr",
        &json!({"project_id": "pr", "reviewed_at": "2026-05-01T00:00:00Z", "note": "n"})
            .to_string(),
    );
    wo!(
        "brief-rnc-earlier",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pe"),
        None,
        "reviewed too early"
    );
    db.brief(
        "b-e",
        "pe",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.closed(
        "moved-6",
        "ui_page",
        "pe",
        "2026-06-01T00:00:00Z",
        "moved after",
    );
    db.config(
        "runtime.brief_reviewed_no_change.pe",
        &json!({"reviewed_at": "2026-04-01T00:00:00Z"}).to_string(),
    );
    wo!(
        "brief-rnc-garbage",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pg"),
        None,
        "garbage declaration"
    );
    db.brief(
        "b-g",
        "pg",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.closed("moved-7", "ui_page", "pg", "2026-06-01T00:00:00Z", "moved");
    db.config("runtime.brief_reviewed_no_change.pg", "{not json");
    wo!(
        "brief-no-stamp",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pt"),
        None,
        "no timestamp"
    );
    db.brief("b-t", "pt", "locked", "", None);
    db.closed("moved-8", "ui_page", "pt", "2026-06-01T00:00:00Z", "moved");
    wo!(
        "brief-created-only",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pc"),
        None,
        "created_at only"
    );
    db.brief("b-c", "pc", "locked", "2026-03-01T00:00:00Z", None);
    db.closed(
        "moved-9",
        "saas_feature",
        "pc",
        "2026-06-01T00:00:00Z",
        "moved",
    );

    // Currency edge cases: more moved work orders than the query reports, a work order that
    // is not closed, one closed with no close time, a brief updated after the moves, and a
    // moved work order of a type that does not stale a brief.
    wo!(
        "brief-many-moved",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pm"),
        None,
        "twelve moved"
    );
    db.brief(
        "b-m",
        "pm",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    for n in 0..12 {
        db.closed(
            &format!("mm-{n}"),
            "ui_page",
            "pm",
            &format!("2026-04-{:02}T00:00:00Z", n + 1),
            &format!("moved {n}"),
        );
    }
    wo!(
        "brief-not-closed",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pn2"),
        None,
        "moved but not closed"
    );
    db.brief(
        "b-n2",
        "pn2",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.conn
        .execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, title, status, created_at, \
             closed_at, work_order_type) VALUES ('nc-1', 'pn2', 'pushed with a close time', 'pushed', ?, \
             '2026-06-01T00:00:00Z', 'ui_page')",
            [OLD],
        )
        .unwrap();
    wo!(
        "brief-no-close-time",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pn3"),
        None,
        "closed, no time"
    );
    db.brief(
        "b-n3",
        "pn3",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.conn
        .execute(
            "INSERT INTO business_work_orders (work_order_id, project_id, title, status, created_at, \
             work_order_type) VALUES ('nc-2', 'pn3', 'closed without a close time', 'closed', ?, 'ui_page')",
            [OLD],
        )
        .unwrap();
    wo!(
        "brief-updated-late",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pu"),
        None,
        "updated after the move"
    );
    db.brief(
        "b-u",
        "pu",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-05-01T00:00:00Z"),
    );
    db.closed(
        "moved-u",
        "ui_page",
        "pu",
        "2026-04-01T00:00:00Z",
        "moved between create and update",
    );
    wo!(
        "brief-other-type",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("pq"),
        None,
        "only a documentation move"
    );
    db.brief(
        "b-q",
        "pq",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.closed(
        "moved-q",
        "documentation",
        "pq",
        "2026-06-01T00:00:00Z",
        "docs only",
    );
    wo!(
        "brief-other-project",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("po"),
        None,
        "move in another project"
    );
    db.brief(
        "b-o",
        "po",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.closed(
        "moved-o",
        "ui_page",
        "someone-else",
        "2026-06-01T00:00:00Z",
        "other project",
    );

    // Cutover edges: provenance (2026-08-19) and ratification (2026-08-02).
    for (id, created) in [
        ("cut-prov-18", "2026-08-18T23:59:59+00:00"),
        ("cut-prov-19", "2026-08-19T00:00:00+00:00"),
        ("cut-prov-19-date", "2026-08-19"),
        ("cut-prov-short", "2026-08-1"),
    ] {
        wo!(
            id,
            Some("data_pipeline"),
            "pushed",
            Some(created),
            Some("s"),
            None,
            "scan, no envelope"
        );
        db.art(id, "security_scan", "", "fine");
    }
    for (id, created) in [
        ("cut-rat-01", "2026-08-01T23:59:59+00:00"),
        ("cut-rat-02", "2026-08-02T00:00:00+00:00"),
        ("cut-rat-03", "2026-08-03T00:00:00+00:00"),
    ] {
        wo!(
            id,
            Some("authentication"),
            "pushed",
            Some(created),
            Some("a"),
            None,
            "contract, no status"
        );
        db.art(id, "api_contract", "", "no status here");
        db.art(id, "security_scan", "", "fine");
    }

    // ---- api_contract_exists (api_endpoint / saas_feature) and its envelope rules
    wo!(
        "api-none",
        Some("api_endpoint"),
        "pushed",
        Some(OLD),
        Some("a"),
        None,
        "no contract"
    );
    wo!(
        "api-old-bare",
        Some("api_endpoint"),
        "pushed",
        Some(OLD),
        Some("a"),
        None,
        "old bare"
    );
    db.art(
        "api-old-bare",
        "api_contract",
        "",
        "# contract\nno status line at all",
    );
    db.art("api-old-bare", "security_scan", "", "clean");
    wo!(
        "api-new-bare",
        Some("api_endpoint"),
        "pushed",
        Some(NEW),
        Some("a"),
        None,
        "new bare"
    );
    db.art("api-new-bare", "api_contract", "", "Status: Ratified");
    wo!(
        "api-mid-bare",
        Some("api_endpoint"),
        "pushed",
        Some(MID),
        Some("a"),
        None,
        "mid bare"
    );
    db.art("api-mid-bare", "api_contract", "", "Status: Ratified");
    wo!(
        "api-new-env-ratified",
        Some("saas_feature"),
        "pushed",
        Some(NEW),
        Some("a"),
        None,
        "ratified"
    );
    db.envelope(
        "api-new-env-ratified",
        "api_contract",
        "",
        "- **Status:** Ratified\n",
        Some("deadbeefcafe1234567890"),
    );
    wo!(
        "api-new-env-nosha",
        Some("saas_feature"),
        "pushed",
        Some(NEW),
        Some("a"),
        None,
        "no sha"
    );
    db.envelope(
        "api-new-env-nosha",
        "api_contract",
        "",
        "status : ratified",
        None,
    );
    wo!(
        "api-new-env-draft",
        Some("saas_feature"),
        "pushed",
        Some(NEW),
        Some("a"),
        None,
        "draft"
    );
    db.envelope(
        "api-new-env-draft",
        "api_contract",
        "",
        "intro\n\n  * Status: DRAFT (v2)\n",
        Some("abc"),
    );
    wo!(
        "api-new-env-missing",
        Some("saas_feature"),
        "pushed",
        Some(NEW),
        Some("a"),
        None,
        "missing status"
    );
    db.envelope(
        "api-new-env-missing",
        "api_contract",
        "",
        "nothing here",
        Some("abc"),
    );
    wo!(
        "api-null-created",
        Some("saas_feature"),
        "pushed",
        None,
        Some("a"),
        None,
        "null created"
    );
    db.art("api-null-created", "api_contract", "", "no status");
    for (i, text) in [
        "\u{17f}tatus: ratified",
        "Status: Rat\u{131}f\u{131}ed",
        "Status: \u{130}x",
        "Status: \u{212a}ilo",
        "\u{1c}Status:Ratified",
        "a\nb\nstatus:\n\nRatified",
        "Status: **Ratified**",
        "Status:",
        "STATUS: RATIFIED",
        "xstatus: ratified",
    ]
    .iter()
    .enumerate()
    {
        let id = format!("api-status-{i}");
        wo!(
            &id,
            Some("saas_feature"),
            "pushed",
            Some(MID),
            Some("a"),
            None,
            "status variants"
        );
        db.art(&id, "api_contract", "", text);
    }
    // api_contract_and_security_review (authentication)
    wo!(
        "auth-none",
        Some("authentication"),
        "pushed",
        Some(OLD),
        Some("a"),
        None,
        "nothing"
    );
    wo!(
        "auth-contract-only",
        Some("authentication"),
        "pushed",
        Some(OLD),
        Some("a"),
        None,
        "contract only"
    );
    db.art("auth-contract-only", "api_contract", "", "x");
    wo!(
        "auth-both",
        Some("authentication"),
        "pushed",
        Some(OLD),
        Some("a"),
        None,
        "both"
    );
    db.art("auth-both", "api_contract", "", "x");
    db.art("auth-both", "security_scan", "", "clean");
    wo!(
        "auth-draft",
        Some("authentication"),
        "pushed",
        Some(NEW),
        Some("a"),
        None,
        "draft"
    );
    db.art("auth-draft", "api_contract", "", "Status: draft");
    db.art("auth-draft", "security_scan", "", "clean");

    // ---- security_scan
    let scans: &[(&str, &str, bool, Option<&str>)] = &[
        ("sec-clean", "All clear.", false, None),
        (
            "sec-negated",
            "No BLOCKED findings. 0 BLOCKED.",
            false,
            None,
        ),
        ("sec-line", "ok\n- BLOCKED: secret in repo\n", false, None),
        ("sec-status", "Status: BLOCKED", false, None),
        ("sec-verdict", "Verdict - final: BLOCKED now", false, None),
        ("sec-dotless", "verd\u{131}ct: BLOCKED", false, None),
        ("sec-dotted", "F\u{130}ND\u{130}NG: BLOCKED", false, None),
        ("sec-inline", "see BLOCKED: reason", false, None),
        ("sec-kelvin", "\u{212a}: x\nBLOC\u{212a}ED: y", false, None),
        ("sec-ws", "\u{1c}* BLOCKED", false, None),
        ("sec-word", "unblocked BLOCKEDX status", false, None),
        ("sec-newwo-bare", "All clear.", true, None),
        (
            "sec-newwo-env",
            "All clear.",
            true,
            Some("abcdef0123456789xx"),
        ),
        (
            "sec-newwo-env-blocked",
            "Result: BLOCKED",
            true,
            Some("abc"),
        ),
    ];
    for (id, content, is_new, env_sha) in scans {
        let created = if *is_new { NEW } else { OLD };
        wo!(
            *id,
            Some("data_pipeline"),
            "pushed",
            Some(created),
            Some("s"),
            None,
            "scan"
        );
        if env_sha.is_some() {
            db.envelope(id, "security_scan", "", content, *env_sha);
        } else {
            db.art(id, "security_scan", "", content);
        }
    }
    wo!(
        "sec-absent",
        Some("data_pipeline"),
        "pushed",
        Some(OLD),
        Some("s"),
        None,
        "absent"
    );
    wo!(
        "sec-empty",
        Some("data_pipeline"),
        "pushed",
        Some(OLD),
        Some("s"),
        None,
        "empty"
    );
    db.art("sec-empty", "security_scan", "", "");
    wo!(
        "sec-env-nogenerator",
        Some("data_pipeline"),
        "pushed",
        Some(NEW),
        Some("s"),
        None,
        "env no generator"
    );
    db.art(
        "sec-env-nogenerator",
        "security_scan",
        "",
        &json!({"__ds_envelope__": 1, "content": "fine", "head_commit_sha": "abc"}).to_string(),
    );

    // ---- independent_review (infrastructure)
    wo!(
        "rev-none",
        Some("infrastructure"),
        "pushed",
        Some(OLD),
        Some("r"),
        None,
        "no verdict"
    );
    let verdicts: Vec<(&str, Option<String>)> = vec![
        ("rev-bare", Some(verdict(json!({"passed": true})))),
        ("rev-garbage", Some("not json at all".into())),
        ("rev-trunc", Some("{\"passed\": tru".into())),
        ("rev-array", Some("[1, 2]".into())),
        ("rev-empty", Some("".into())),
    ];
    for (id, content) in verdicts {
        wo!(
            id,
            Some("infrastructure"),
            "pushed",
            Some(OLD),
            Some("r"),
            None,
            "verdict"
        );
        db.art(id, "review_verdict", "", &content.unwrap());
    }
    let enveloped: Vec<(&str, String, Option<&str>)> = vec![
        ("rev-pass", verdict(json!({"passed": true})), Some("abc")),
        ("rev-pass-nosha", verdict(json!({"passed": true})), None),
        ("rev-invalid", "{oops".into(), Some("abc")),
        ("rev-invalid-multiline", "{\n  \"a\": 1,\n}".into(), None),
        ("rev-array-env", "[]".into(), None),
        (
            "rev-unrev-reason",
            verdict(
                json!({"passed": false, "unreviewable": true, "unreviewable_reason": "grader refused"}),
            ),
            None,
        ),
        (
            "rev-unrev-default",
            verdict(json!({"unreviewable": 1})),
            None,
        ),
        (
            "rev-unrev-reason-obj",
            verdict(json!({"unreviewable": true, "unreviewable_reason": {"a": [1, "b"]}})),
            None,
        ),
        ("rev-incomplete", verdict(json!({"passed": false})), None),
        (
            "rev-incomplete-empty",
            verdict(json!({"passed": false, "summary": "  ", "gaps": []})),
            None,
        ),
        (
            "rev-summary",
            verdict(json!({"passed": false, "summary": "  it failed  "})),
            None,
        ),
        (
            "rev-gap-wos",
            verdict(json!({"passed": false, "summary": "s",
            "spawned_work_orders": [{"work_order_id": "g1"}, {"work_order_id": "g2", "title": "t"}, {}]})),
            None,
        ),
        (
            "rev-role-summary",
            verdict(json!({"passed": false,
            "completion": {"summary": "all is well"},
            "correctness": {"summary": "wrong output", "violations": [{"file": "a.py", "line": 12, "detail": "  bad  thing "}]},
            "scores": {"completion_score": 1.0, "correctness_score": 0.786, "quality_score": 0.62,
                       "composite_score": 0.8598}})),
            None,
        ),
        (
            "rev-role-order",
            verdict(json!({"passed": false,
            "completion": {"summary": "c"}, "quality": {"summary": "q"}, "falsification": {"summary": "f"},
            "scores": {"completion_score": 0.9, "quality_score": 0.5, "falsification_score": 0.7}})),
            None,
        ),
        (
            "rev-scores-int-bool",
            verdict(json!({"passed": false, "summary": "x",
            "scores": {"completion_score": 1, "correctness_score": true, "quality_score": "no",
                       "composite_score": 0}})),
            None,
        ),
        (
            "rev-tie",
            verdict(json!({"passed": false, "summary": "x",
            "scores": {"completion_score": 0.125, "correctness_score": 0.375, "quality_score": 0.125}})),
            None,
        ),
        (
            "rev-objection-rule",
            verdict(json!({"passed": false, "gaps": [
            {"title": "spawned, no text"}, {"rule": "no-bare-except", "file": "x.py"},
            {"detail": "later"}]})),
            None,
        ),
        (
            "rev-objection-long",
            verdict(json!({"passed": false, "summary": "s",
            "failure_reasons": [{"detail": "d".repeat(400), "file": "f.py", "line": 3}]})),
            None,
        ),
        (
            "rev-objection-nonstr",
            verdict(json!({"passed": false, "summary": "s",
            "failure_reasons": [{"detail": 42, "file": 3.5, "line": [1]}]})),
            None,
        ),
        (
            "rev-findings-nondict",
            verdict(json!({"passed": false, "summary": "s",
            "failure_reasons": ["a string", 3, null]})),
            None,
        ),
        (
            "rev-unexecuted",
            verdict(json!({"passed": false, "summary": "s", "test_execution": {
            "registered": 3, "executed": 1, "basis": "not_run_at_verify",
            "unexecuted": [{"expr": "t", "reason": "  approval denied by the sandbox  "}]}})),
            None,
        ),
        (
            "rev-executed",
            verdict(json!({"passed": false, "summary": "s", "test_execution": {
            "registered": 3, "executed": 3, "basis": "executed"}})),
            None,
        ),
        (
            "rev-exec-zero",
            verdict(json!({"passed": false, "summary": "s", "test_execution": {"registered": 0}})),
            None,
        ),
        (
            "rev-exec-bool",
            verdict(json!({"passed": false, "summary": "s", "test_execution": {
            "registered": true, "executed": null, "unexecuted": [3]}})),
            None,
        ),
        (
            "rev-exec-neg",
            verdict(json!({"passed": false, "summary": "s", "test_execution": {"registered": -1}})),
            None,
        ),
        (
            "rev-exec-longreason",
            verdict(json!({"passed": false, "summary": "s", "test_execution": {
            "registered": 2, "unexecuted": [{"reason": "r".repeat(300)}]}})),
            None,
        ),
        (
            "rev-unicode",
            verdict(json!({"passed": false, "summary": "caf\u{e9} \u{1f600} \"q\" it's"})),
            None,
        ),
        (
            "rev-spawned-badtype",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": 3})),
            None,
        ),
        (
            "rev-spawned-null",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": null})),
            None,
        ),
        (
            "rev-spawned-str",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": ""})),
            None,
        ),
        (
            "rev-spawned-nonstr-id",
            verdict(
                json!({"passed": false, "summary": "s", "spawned_work_orders": [{"work_order_id": 5}]}),
            ),
            None,
        ),
        (
            "rev-summary-nonstr",
            verdict(json!({"passed": false, "summary": 5})),
            None,
        ),
        ("rev-passed-str", verdict(json!({"passed": "yes"})), None),
        (
            "rev-passed-zero",
            verdict(json!({"passed": 0, "summary": "z"})),
            None,
        ),
        (
            "rev-dup-key",
            "{\"passed\": true, \"passed\": false, \"summary\": \"dup\"}".into(),
            None,
        ),
        ("rev-nan", "{\"passed\": NaN}".into(), None),
    ];
    for (id, content, sha) in enveloped {
        wo!(
            id,
            Some("infrastructure"),
            "pushed",
            Some(OLD),
            Some("r"),
            None,
            "verdict"
        );
        db.envelope(id, "review_verdict", "", &content, sha);
    }
    wo!(
        "rev-env-nogen",
        Some("infrastructure"),
        "pushed",
        Some(OLD),
        Some("r"),
        None,
        "no generator"
    );
    db.art(
        "rev-env-nogen",
        "review_verdict",
        "",
        &json!({"__ds_envelope__": 1, "generator": "", "content": "{\"passed\": true}"})
            .to_string(),
    );

    // ---- all_tests_pass (deployment) and executable_ac
    wo!(
        "tests-none",
        Some("deployment"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "no checks"
    );
    wo!(
        "tests-sql-only",
        Some("deployment"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "sql only"
    );
    db.task(
        "tests-sql-only",
        1,
        "sql",
        "complete",
        Some("SQL-CHECK: SELECT 1"),
    );
    wo!(
        "tests-test",
        Some("deployment"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "has test checks"
    );
    db.task(
        "tests-test",
        1,
        "a",
        "complete",
        Some("TEST-CHECK: tests/unit/test_x.py::test_a\nprose line"),
    );
    db.task(
        "tests-test",
        2,
        "b",
        "complete",
        Some("  test-check:   cmd: pytest -q  \nSQL-CHECK: SELECT 1"),
    );
    wo!(
        "ac-attested",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "attested"
    );
    db.task("ac-attested", 1, "design", "complete", Some("prose only"));
    db.envelope(
        "ac-attested",
        "review_verdict",
        "",
        &verdict(json!({"passed": true, "certification_basis": "operator_attested"})),
        None,
    );
    wo!(
        "ac-attested-failed",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "failed attestation"
    );
    db.task("ac-attested-failed", 1, "design", "complete", None);
    db.envelope(
        "ac-attested-failed",
        "review_verdict",
        "",
        &verdict(json!({"passed": false, "certification_basis": "operator_attested"})),
        None,
    );
    wo!(
        "ac-attested-list",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "attested list"
    );
    db.art("ac-attested-list", "review_verdict", "", "[1]");
    wo!(
        "ac-attested-garbage",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "garbage verdict"
    );
    db.art("ac-attested-garbage", "review_verdict", "", "{{");
    wo!(
        "ac-no-tasks",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "no tasks"
    );
    wo!(
        "ac-unknown",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "unknown kind"
    );
    db.task("ac-unknown", 1, "u", "complete", Some("FOO-CHECK: whatever 'quoted'\nPERF-CHECK: fast\n\u{131}ODO-CHECK: x\nTE\u{17f}T-CHECK: x"));
    wo!(
        "ac-many-fail",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "many failures"
    );
    for n in 0..8u32 {
        db.task(
            "ac-many-fail",
            n,
            &format!("t{n}"),
            "complete",
            Some(&format!("BAD{n}-CHECK: e{n}")),
        );
    }
    wo!(
        "ac-many-notrun",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "many not run"
    );
    for n in 0..5u32 {
        db.task(
            "ac-many-notrun",
            n,
            &format!("t{n}"),
            "complete",
            Some(&format!("TEST-CHECK: x{n}\nSQL-CHECK: SELECT {n}")),
        );
    }
    wo!(
        "ac-dup-titles",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "duplicate titles"
    );
    db.task(
        "ac-dup-titles",
        1,
        "same",
        "complete",
        Some("TEST-CHECK: first\nTEST-CHECK: first2"),
    );
    db.task(
        "ac-dup-titles",
        2,
        "other",
        "complete",
        Some("SQL-CHECK: SELECT 2"),
    );
    db.task(
        "ac-dup-titles",
        3,
        "same",
        "complete",
        Some("SQL-CHECK: SELECT 3"),
    );
    wo!(
        "ac-token-forms",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "token forms"
    );
    db.task(
        "ac-token-forms",
        1,
        "forms",
        "complete",
        Some("TEST-CHECK : spaced\n\tSQL-CHECK:\tSELECT 1\nSQLCHECK: x\nSQL_CHECK: y\n9-CHECK: z\n-CHECK: w\nA-CHECK:\nsql-check: lower\r\nTEST-CHECK: a\u{2028}TEST-CHECK: b\u{85}TEST-CHECK: c\u{1c}x-CHECK: d"),
    );
    wo!(
        "ac-quotes",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "quotes"
    );
    db.task(
        "ac-quotes",
        1,
        "q",
        "complete",
        Some("TEST-CHECK: it's \"mixed\" \\ caf\u{e9} \u{1f600} \u{7f}\nUNK-CHECK: it's"),
    );
    wo!(
        "ac-carried",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "carried tasks"
    );
    db.task_with_id(
        "ac-carried",
        "ct-1",
        1,
        "kept",
        "complete",
        Some("TEST-CHECK: kept"),
    );
    db.task_with_id(
        "ac-carried",
        "ct-2",
        2,
        "moved",
        "deleted",
        Some("FOO-CHECK: moved away"),
    );
    db.task_with_id(
        "ac-carried",
        "ct-3",
        3,
        "unrecorded",
        "deleted",
        Some("BAR-CHECK: still counts"),
    );
    db.art(
        "ac-carried",
        "report",
        "carry_over",
        &json!({"moved": [{"from_task_id": "ct-2"}, {"from_task_id": ""}, "junk", {"x": 1}]})
            .to_string(),
    );
    wo!(
        "ac-carried-badrec",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "carry record unusable"
    );
    db.task_with_id(
        "ac-carried-badrec",
        "cb-1",
        1,
        "a",
        "complete",
        Some("FOO-CHECK: a"),
    );
    db.art("ac-carried-badrec", "report", "carry_over", "not json");
    wo!(
        "ac-carried-unhashable",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "unhashable id"
    );
    db.task_with_id(
        "ac-carried-unhashable",
        "cu-1",
        1,
        "a",
        "complete",
        Some("FOO-CHECK: a"),
    );
    db.art(
        "ac-carried-unhashable",
        "report",
        "carry_over",
        &json!({"moved": [{"from_task_id": "cu-1"}, {"from_task_id": ["x"]}]}).to_string(),
    );
    wo!(
        "ac-carried-list",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "carry payload not a dict"
    );
    db.task_with_id(
        "ac-carried-list",
        "cl-1",
        1,
        "a",
        "complete",
        Some("FOO-CHECK: a"),
    );
    db.art("ac-carried-list", "report", "carry_over", "[1]");

    for count in [3usize, 4, 5, 6] {
        let id = format!("ac-{count}-fail");
        wo!(
            &id,
            Some("documentation"),
            "pushed",
            Some(OLD),
            Some("t"),
            None,
            "n failing checks"
        );
        for n in 0..count {
            db.task(
                &id,
                n as u32,
                &format!("t{n}"),
                "complete",
                Some(&format!("BAD{n}-CHECK: e{n}")),
            );
        }
        let id = format!("ac-{count}-notrun");
        wo!(
            &id,
            Some("documentation"),
            "pushed",
            Some(OLD),
            Some("t"),
            None,
            "n unrun checks"
        );
        for n in 0..count {
            db.task(
                &id,
                n as u32,
                &format!("t{n}"),
                "complete",
                Some(&format!("SQL-CHECK: SELECT {n}")),
            );
        }
    }
    wo!(
        "ac-mixed-kinds",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("t"),
        None,
        "kinds in one note"
    );
    db.task(
        "ac-mixed-kinds",
        1,
        "m",
        "complete",
        Some("TEST-CHECK: a\nSQL-CHECK: b\nTEST-CHECK: c\nZED-CHECK: z"),
    );

    // ---- tasks_done (not in the preview, compared separately) and carry-over exemptions
    wo!(
        "td-open",
        Some("documentation"),
        "in_progress",
        Some(OLD),
        Some("t"),
        None,
        "open tasks"
    );
    for (n, (title, status)) in [
        ("first one", "pending"),
        ("it's the \"second\"", "in_progress"),
        ("third\u{2028}", "blocked"),
        ("fourth", "pending"),
        ("fifth", "deleted"),
        ("done", "complete"),
        ("dropped", "cancelled"),
    ]
    .iter()
    .enumerate()
    {
        db.task("td-open", n as u32, title, status, Some("prose"));
    }
    wo!(
        "td-three",
        Some("documentation"),
        "in_progress",
        Some(OLD),
        Some("t"),
        None,
        "exactly three"
    );
    for n in 0..3u32 {
        db.task("td-three", n, &format!("task {n}"), "pending", None);
    }
    wo!(
        "td-carried",
        Some("documentation"),
        "in_progress",
        Some(OLD),
        Some("t"),
        None,
        "carried"
    );
    db.task_with_id("td-carried", "tc-1", 1, "carried away", "deleted", None);
    db.task_with_id(
        "td-carried",
        "tc-2",
        2,
        "deleted, no record",
        "deleted",
        None,
    );
    db.art(
        "td-carried",
        "report",
        "carry_over",
        &json!({"moved": [{"from_task_id": "tc-1"}]}).to_string(),
    );
    wo!(
        "td-clean",
        Some("documentation"),
        "in_progress",
        Some(OLD),
        Some("t"),
        None,
        "all done"
    );
    db.task("td-clean", 1, "a", "complete", None);
    db.task("td-clean", 2, "b", "cancelled", None);

    // ---- change_impact_affirmed
    wo!(
        "impact-old",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("i"),
        None,
        "grandfathered"
    );
    wo!(
        "impact-new-missing",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("i"),
        None,
        "missing"
    );
    wo!(
        "impact-new-affirmed",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("i"),
        None,
        "affirmed"
    );
    db.art(
        "impact-new-affirmed",
        "impact_affirmation",
        "",
        "- [ ] auth\n",
    );
    wo!(
        "impact-boundary",
        Some("documentation"),
        "pushed",
        Some("2026-08-02T00:00:00+00:00"),
        Some("i"),
        None,
        "on the cutover day"
    );
    wo!(
        "impact-empty-created",
        Some("documentation"),
        "pushed",
        Some(""),
        Some("i"),
        None,
        "empty created_at"
    );

    // ---- structural invariants
    wo!(
        "st-short",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        Some("m-st-1"),
        "one task, lone milestone"
    );
    db.created_event("st-short", "{\"work_order_id\": \"st-short\"}");
    db.task("st-short", 1, "only", "complete", Some("TEST-CHECK: x"));
    wo!(
        "st-ok",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        Some("m-st-2"),
        "two tasks, two siblings"
    );
    db.created_event("st-ok", "{\"work_order_id\": \"st-ok\"}");
    db.task("st-ok", 1, "a", "complete", Some("TEST-CHECK: x"));
    db.task("st-ok", 2, "b", "complete", None);
    wo!(
        "st-sibling",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        Some("m-st-2"),
        "sibling"
    );
    wo!(
        "st-excepted",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        Some("m-st-3"),
        "has a recorded exception"
    );
    db.created_event("st-excepted", "{\"work_order_id\": \"st-excepted\"}");
    db.art(
        "st-excepted",
        "operator_decision",
        "structure_exception",
        "correctly sized for these reasons",
    );
    wo!(
        "st-excepted-empty",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        Some("m-st-4"),
        "empty exception text"
    );
    db.created_event(
        "st-excepted-empty",
        "{\"work_order_id\": \"st-excepted-empty\"}",
    );
    db.art(
        "st-excepted-empty",
        "operator_decision",
        "structure_exception",
        "",
    );
    wo!(
        "st-no-milestone",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        None,
        "no milestone"
    );
    db.created_event(
        "st-no-milestone",
        "{\"work_order_id\": \"st-no-milestone\"}",
    );
    db.task("st-no-milestone", 1, "a", "complete", None);
    db.task("st-no-milestone", 2, "b", "complete", None);
    wo!(
        "st-no-event",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        Some("m-st-5"),
        "raw insert, no event"
    );
    wo!(
        "st-long-milestone",
        Some("documentation"),
        "pushed",
        Some(NEW),
        Some("st"),
        Some("0123456789abcdef-long"),
        "long milestone id"
    );
    db.created_event(
        "st-long-milestone",
        "{\"work_order_id\": \"st-long-milestone\"}",
    );
    db.task("st-long-milestone", 1, "a", "complete", None);
    db.task("st-long-milestone", 2, "b", "complete", None);

    // ---- phase: every status the table knows
    for (n, status) in [
        "created",
        "in_progress",
        "in_review",
        "pushed",
        "ci_issues",
        "closed",
        "blocked",
        "cancelled",
        "deleted",
    ]
    .iter()
    .enumerate()
    {
        let id = format!("phase-{n}-{status}");
        wo!(
            &id,
            Some("documentation"),
            status,
            Some(OLD),
            Some("ph"),
            None,
            "phase"
        );
    }

    // ---- type gates: undeclared, odd gate lists, unknown gate names
    wo!(
        "type-null",
        None,
        "pushed",
        Some(OLD),
        Some("ty"),
        None,
        "no type"
    );
    wo!(
        "type-undeclared",
        Some("not_a_type"),
        "pushed",
        Some(OLD),
        Some("ty"),
        None,
        "undeclared type"
    );
    wo!(
        "type-weird",
        Some("weird_type"),
        "pushed",
        Some(OLD),
        Some("ty"),
        None,
        "odd gate names"
    );
    db.conn
        .execute(
            "INSERT INTO business_work_order_types (type_id, label, pre_build_gate, post_build_gate) \
             VALUES ('weird_type', 'w', 'frobnicate||spec_approved', 'security_scan|Security_Scan|')",
            [],
        )
        .unwrap();
    wo!(
        "type-games",
        Some("game_mechanic"),
        "pushed",
        Some(OLD),
        Some("ty"),
        None,
        "disk gates"
    );
    wo!(
        "type-pages",
        Some("ui_component"),
        "pushed",
        Some(OLD),
        Some("pl"),
        None,
        "ui component with locked brief"
    );

    // ---- checkout binding
    wo!(
        "bound-yes",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("cb"),
        None,
        "bound"
    );
    db.envelope(
        "bound-yes",
        "report",
        "delivery_boundary",
        &json!({"checkout_bound": true, "start_commit": "abc"}).to_string(),
        Some("abc"),
    );
    wo!(
        "bound-no",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("cb"),
        None,
        "not bound"
    );
    db.art(
        "bound-no",
        "report",
        "delivery_boundary",
        &json!({"checkout_bound": false}).to_string(),
    );
    wo!(
        "bound-garbage",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("cb"),
        None,
        "garbage boundary"
    );
    db.art("bound-garbage", "report", "delivery_boundary", "nope");
    wo!(
        "bound-list",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("cb"),
        None,
        "list boundary"
    );
    db.art("bound-list", "report", "delivery_boundary", "[true]");
    wo!(
        "bound-int",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("cb"),
        None,
        "truthy int"
    );
    db.art(
        "bound-int",
        "report",
        "delivery_boundary",
        &json!({"checkout_bound": 1}).to_string(),
    );

    // ---- Cases added after the first mutation run, each one a mutant the parity test missed.

    // Check-token spellings: an underscore or digit inside the kind, the Kelvin sign standing in
    // for K, and near misses.
    wo!(
        "ac-token-edges",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("a"),
        None,
        "token edges"
    );
    db.task(
        "ac-token-edges",
        1,
        "t",
        "complete",
        Some(
            "MY_KIND-CHECK: under\nA1-CHECK: digit\n\u{212a}IND-CHECK: kelvin first\n\
             KI\u{212a}ND-CHECK: kelvin body\nTEST-CHEC\u{212a}: kelvin literal\n\
             TEST-CHECK:\u{212a}\nTEST CHECK: space\n_X-CHECK: lead",
        ),
    );

    // Security-scan wording: what makes a line a BLOCKED marker and what does not.
    let more_scans: &[(&str, &str)] = &[
        ("sec2-line-nocolon", "ok\n- BLOCKED secret in repo\n"),
        ("sec2-unblocked-colon", "unblocked: yes"),
        ("sec2-space-colon", "see BLOCKED : reason"),
        ("sec2-statuses", "statuses: BLOCKED"),
        ("sec2-line-blockedx", "BLOCKEDX line\nfine"),
        ("sec2-status-blockedx", "Status: BLOCKEDX"),
        ("sec2-label-then-text", "Finding two items: BLOCKED"),
        ("sec2-lower", "result : blocked"),
        ("sec2-crlf", "fine\r\nBLOCKED item\r\n"),
        ("sec2-bullet-star", "  *   BLOCKED"),
        ("sec2-dash-only", "-BLOCKED"),
    ];
    for (id, content) in more_scans {
        wo!(
            *id,
            Some("data_pipeline"),
            "pushed",
            Some(OLD),
            Some("s"),
            None,
            "scan wording"
        );
        db.art(id, "security_scan", "", content);
    }
    // More ways to spell the status line of a spec.
    for (i, text) in [
        "**Status**: Ratified",
        "status:ratified",
        "- Status: ratified\nStatus: draft",
        "Status:\t\u{a0}Ratified",
    ]
    .iter()
    .enumerate()
    {
        let id = format!("api-status2-{i}");
        wo!(
            &id,
            Some("saas_feature"),
            "pushed",
            Some(MID),
            Some("a"),
            None,
            "status variants"
        );
        db.art(&id, "api_contract", "", text);
    }

    // A creation time that is the empty string counts as before every cutover.
    wo!(
        "empty-created-sec",
        Some("data_pipeline"),
        "pushed",
        Some(""),
        Some("s"),
        None,
        "empty created"
    );
    db.art("empty-created-sec", "security_scan", "", "All clear.");
    wo!(
        "empty-created-api",
        Some("saas_feature"),
        "pushed",
        Some(""),
        Some("a"),
        None,
        "empty created"
    );
    db.art("empty-created-api", "api_contract", "", "no status");

    // Currency: the newest of two locked briefs decides; a work order closed at the very
    // instant the brief was locked does not stale it; a declaration whose date is not text is
    // ignored.
    wo!(
        "brief-two",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("p2b"),
        None,
        "two briefs"
    );
    db.brief(
        "b-2a",
        "p2b",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.brief(
        "b-2b",
        "p2b",
        "locked",
        "2026-06-01T00:00:00Z",
        Some("2026-06-02T00:00:00Z"),
    );
    db.closed(
        "moved-2b",
        "ui_page",
        "p2b",
        "2026-05-01T00:00:00Z",
        "between the two locks",
    );
    wo!(
        "brief-same-instant",
        Some("ui_page"),
        "pushed",
        Some(OLD),
        Some("peq"),
        None,
        "closed at the lock"
    );
    db.brief(
        "b-eq",
        "peq",
        "locked",
        "2026-03-01T00:00:00Z",
        Some("2026-03-02T00:00:00Z"),
    );
    db.closed(
        "moved-eq",
        "ui_page",
        "peq",
        "2026-03-02T00:00:00Z",
        "same instant",
    );
    for (id, project, value) in [
        ("brief-rnc-number", "pr1", json!({"reviewed_at": 99999})),
        ("brief-rnc-null", "pr2", json!({"reviewed_at": null})),
        ("brief-rnc-list", "pr3", json!(["reviewed_at"])),
    ] {
        wo!(
            id,
            Some("ui_page"),
            "pushed",
            Some(OLD),
            Some(project),
            None,
            "declaration that is not a date"
        );
        db.brief(
            &format!("b-{project}"),
            project,
            "locked",
            "2026-03-01T00:00:00Z",
            Some("2026-03-02T00:00:00Z"),
        );
        db.closed(
            &format!("moved-{project}"),
            "ui_page",
            project,
            "2026-04-01T00:00:00Z",
            "moved",
        );
        db.config(
            &format!("runtime.brief_reviewed_no_change.{project}"),
            &value.to_string(),
        );
    }

    // A type whose id is the empty string is looked up by nobody; a type may name the one gate
    // that no shipped type names.
    db.conn
        .execute(
            "INSERT INTO business_work_order_types (type_id, label, pre_build_gate, post_build_gate) \
             VALUES ('', 'blank', 'security_scan', NULL)",
            [],
        )
        .unwrap();
    wo!(
        "type-blank",
        Some(""),
        "pushed",
        Some(OLD),
        Some("ty"),
        None,
        "blank type"
    );
    db.conn
        .execute(
            "INSERT INTO business_work_order_types (type_id, label, pre_build_gate, post_build_gate) \
             VALUES ('review_md_type', 'r', 'independent_review_passed', NULL)",
            [],
        )
        .unwrap();
    wo!(
        "type-review-md",
        Some("review_md_type"),
        "pushed",
        Some(OLD),
        Some("ty"),
        None,
        "review md"
    );

    // Verdict shapes.
    let more_verdicts: Vec<(&str, String)> = vec![
        (
            "rev2-spawned-str",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": "abc"})),
        ),
        (
            "rev2-spawned-dict",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": {"a": 1}})),
        ),
        (
            "rev2-spawned-dict-empty",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": {}})),
        ),
        (
            "rev2-spawned-list-int",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": [1]})),
        ),
        (
            "rev2-spawned-list-str",
            verdict(json!({"passed": false, "summary": "s", "spawned_work_orders": ["x"]})),
        ),
        (
            "rev2-spawned-list-missing-id",
            verdict(
                json!({"passed": false, "summary": "s", "spawned_work_orders": [{"title": "t"}]}),
            ),
        ),
        (
            "rev2-gap-and-objection",
            verdict(json!({"passed": false, "summary": "s",
                "spawned_work_orders": [{"work_order_id": "g1"}],
                "failure_reasons": [{"detail": "bad", "file": "a.py", "line": 4}],
                "test_execution": {"registered": 1, "executed": 0}})),
        ),
        (
            "rev2-line-zero",
            verdict(
                json!({"passed": false, "failure_reasons": [{"detail": "d", "file": "a.py", "line": 0}]}),
            ),
        ),
        (
            "rev2-file-empty",
            verdict(
                json!({"passed": false, "failure_reasons": [{"detail": "d", "file": "", "line": 7}]}),
            ),
        ),
        (
            "rev2-detail-falsy-rule",
            verdict(
                json!({"passed": false, "failure_reasons": [{"detail": "", "rule": "  the-rule  "}]}),
            ),
        ),
        (
            "rev2-unrev-reason-empty",
            verdict(json!({"unreviewable": true, "unreviewable_reason": ""})),
        ),
        (
            "rev2-spawned-only",
            verdict(
                json!({"passed": false, "spawned_work_orders": [{"work_order_id": "g1", "title": "t"}]}),
            ),
        ),
        (
            "rev2-unscored-last",
            verdict(
                json!({"passed": false, "completion": {"summary": "A"}, "quality": {"summary": "B"},
                "scores": {"quality_score": 0.9}}),
            ),
        ),
        (
            "rev2-summary-padded",
            verdict(json!({"passed": false, "completion": {"summary": "  padded  "}})),
        ),
        (
            "rev2-correctness-quality-tie",
            verdict(
                json!({"passed": false, "correctness": {"summary": "c"}, "quality": {"summary": "q"},
                "scores": {"correctness_score": 0.5, "quality_score": 0.5}}),
            ),
        ),
        (
            "rev2-correctness-quality-unscored",
            verdict(
                json!({"passed": false, "correctness": {"summary": "c"}, "quality": {"summary": "q"}}),
            ),
        ),
        (
            "rev2-scores-nonfinite",
            "{\"passed\": false, \"summary\": \"s\", \"scores\": {\"quality_score\": NaN, \
             \"completion_score\": -Infinity, \"correctness_score\": Infinity, \
             \"composite_score\": NaN}}"
                .to_string(),
        ),
        (
            "rev2-passed-zero-float",
            "{\"passed\": 0.0, \"summary\": \"z\"}".to_string(),
        ),
        (
            "rev2-passed-neg-zero",
            "{\"passed\": -0.0, \"summary\": \"z\"}".to_string(),
        ),
        ("rev2-passed-float", "{\"passed\": 0.5}".to_string()),
        (
            "rev2-exec-first-blank",
            verdict(
                json!({"passed": false, "summary": "s", "test_execution": {"registered": 2, "unexecuted": [{"reason": "   "}, {"reason": "second"}]}}),
            ),
        ),
        (
            "rev2-exec-first-not-dict",
            verdict(
                json!({"passed": false, "summary": "s", "test_execution": {"registered": 2, "unexecuted": ["a string", {"reason": "second"}]}}),
            ),
        ),
        (
            "rev2-exec-unexecuted-dict",
            verdict(
                json!({"passed": false, "summary": "s", "test_execution": {"registered": 2, "unexecuted": {"reason": "r"}}}),
            ),
        ),
        (
            "rev2-exec-executed-text",
            verdict(
                json!({"passed": false, "summary": "s", "test_execution": {"registered": 2, "executed": "one"}}),
            ),
        ),
        (
            "rev2-exec-basis-other",
            verdict(
                json!({"passed": false, "summary": "s", "test_execution": {"registered": 2, "basis": "reading"}}),
            ),
        ),
        (
            "rev2-exec-float",
            verdict(
                json!({"passed": false, "summary": "s", "test_execution": {"registered": 2.0}}),
            ),
        ),
    ];
    for (id, content) in &more_verdicts {
        wo!(
            *id,
            Some("infrastructure"),
            "pushed",
            Some(OLD),
            Some("r"),
            None,
            "verdict"
        );
        db.envelope(id, "review_verdict", "", content, None);
    }

    // A verdict that is not an object, on a work order whose tasks register a check (so the
    // attestation lookup in the executable-check gate does not refuse it first).
    wo!(
        "rev2-array-with-checks",
        Some("infrastructure"),
        "pushed",
        Some(OLD),
        Some("r"),
        None,
        "list verdict"
    );
    db.task(
        "rev2-array-with-checks",
        1,
        "t",
        "complete",
        Some("TEST-CHECK: tests/test_a.py::test_a"),
    );
    db.envelope("rev2-array-with-checks", "review_verdict", "", "[1]", None);

    // A carry-over record naming a task whose id is the empty string exempts nothing.
    wo!(
        "td-carried-empty-id",
        Some("documentation"),
        "pushed",
        Some(OLD),
        Some("a"),
        None,
        "empty carried id"
    );
    db.task_with_id("td-carried-empty-id", "", 1, "empty id", "deleted", None);
    db.art(
        "td-carried-empty-id",
        "report",
        "carry_over",
        &json!({"moved": [{"from_task_id": ""}, {"from_task_id": 0}, {"from_task_id": null}]})
            .to_string(),
    );

    // A work order that does not exist.
    ids.push("no-such-work-order".to_string());
    ids
}

fn make_db(exe: &str, dir: &Path, name: &str) -> std::path::PathBuf {
    let path = dir.join(name);
    common::py(exe, PY_BOOTSTRAP, &[path.to_str().unwrap()]).expect("bootstrap");
    path
}

fn python_results(exe: &str, db: &Path, ids: &[String]) -> Value {
    let out = common::py(
        exe,
        PY_GATES,
        &[db.to_str().unwrap(), &serde_json::to_string(ids).unwrap()],
    )
    .expect("python gates");
    serde_json::from_str(&out).expect("python output")
}

/// Compare the Python and Rust preview of every id, whole and in key order.
fn compare(exe: &str, db: &Path, ids: &[String]) -> (usize, usize, Value) {
    let py = python_results(exe, db, ids);
    let staling: Vec<String> = py["staling"]
        .as_array()
        .unwrap()
        .iter()
        .map(|s| s.as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        staling,
        PreviewOptions::default().staling_types,
        "the built-in staling types differ from Python's registry"
    );
    let opts = PreviewOptions {
        staling_types: staling,
    };
    let conn = Connection::open_with_flags(db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let (mut compared, mut errors) = (0, 0);
    let mut bad = Vec::new();
    for id in ids {
        let want = &py["results"][id];
        let got = preview_close_gates(&conn, id, &opts);
        match (want.get("__error__"), got) {
            (Some(_), Err(_)) => errors += 1,
            (Some(e), Ok(v)) => bad.push(format!("{id}: python raised {e}, rust returned {v}")),
            (None, Err(e)) => bad.push(format!("{id}: rust failed ({e}), python returned {want}")),
            (None, Ok(v)) => {
                compared += 1;
                if serde_json::to_string(&v).unwrap() != serde_json::to_string(want).unwrap() {
                    bad.push(format!(
                        "{id}:\n  rust   {}\n  python {}",
                        serde_json::to_string_pretty(&v).unwrap(),
                        serde_json::to_string_pretty(want).unwrap()
                    ));
                }
            }
        }
        let want_tasks = &py["tasks"][id];
        match (want_tasks.get("__error__"), read_wo_tasks(&conn, id)) {
            (Some(_), Err(_)) => {}
            (None, Ok(tasks)) => {
                let shown: Vec<Value> = tasks
                    .iter()
                    .map(|t| {
                        json!({"task_id": sql_value(&t.task_id), "title": sql_value(&t.title),
                               "description": t.description, "status": sql_value(&t.status),
                               "acceptance_criteria": t.acceptance_criteria})
                    })
                    .collect();
                if json!(shown) != *want_tasks {
                    bad.push(format!("{id}: tasks rust {shown:?} python {want_tasks}"));
                }
            }
            (w, g) => bad.push(format!("{id}: tasks error mismatch {w:?} vs {g:?}")),
        }
        let want_td = &py["tasks_done"][id];
        let got_td = check_tasks_done(&conn, id);
        match (want_td.get("__error__"), got_td) {
            (Some(_), Err(_)) => {}
            (None, Ok(v)) => {
                if json!(v) != *want_td {
                    bad.push(format!("{id}: tasks_done rust {v:?} python {want_td}"));
                }
            }
            (w, g) => bad.push(format!("{id}: tasks_done error mismatch {w:?} vs {g:?}")),
        }
    }
    assert!(
        bad.is_empty(),
        "{} disagreements:\n{}",
        bad.len(),
        bad.join("\n")
    );
    (compared, errors, py)
}

#[test]
fn preview_matches_python_over_every_scenario() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let path = make_db(&exe, dir.path(), "head.db");
    let ids = seed(&Db::new(&path));
    let (compared, errors, py) = compare(&exe, &path, &ids);
    assert!(compared > 130, "only {compared} work orders were compared");
    // Python raises on exactly the stored shapes the port refuses (a verdict that is a JSON
    // array); both sides must have refused them.
    assert!(
        errors >= 2,
        "expected the malformed-verdict work orders to raise, got {errors}"
    );

    // The scenarios must reach every status and every gate, or a branch could go untested.
    let mut statuses = std::collections::BTreeSet::new();
    let mut gates = std::collections::BTreeSet::new();
    let mut failure_heads = std::collections::BTreeSet::new();
    for id in &ids {
        let r = &py["results"][id];
        for g in r["gates"].as_array().into_iter().flatten() {
            statuses.insert(g["status"].as_str().unwrap().to_string());
            gates.insert(g["gate"].as_str().unwrap().to_string());
            for f in g["failures"].as_array().unwrap() {
                let s = f.as_str().unwrap();
                failure_heads.insert(s.split([':', ' ']).next().unwrap().to_string());
            }
        }
    }
    assert_eq!(statuses.len(), 3, "statuses reached: {statuses:?}");
    for want in [
        "design_brief_locked",
        "api_contract_exists",
        "api_contract_and_security_review",
        "security_scan",
        "independent_review",
        "all_tests_pass",
        "executable_ac",
        "change_impact_affirmed",
        "structural_invariants",
        "phase",
        "checkout_binding",
        "frobnicate",
        "spec_approved",
        "game_validate",
        "design_critique",
        "anti_slop_passed",
    ] {
        assert!(
            gates.contains(want),
            "gate {want} was never reached: {gates:?}"
        );
    }
}

#[test]
fn missing_tables_and_columns_match_python() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let variants: [(&str, &[&str]); 5] = [
        (
            "no-artifacts.db",
            &["DROP TABLE business_work_order_artifacts"],
        ),
        (
            "no-ac-column.db",
            &["ALTER TABLE business_tasks DROP COLUMN acceptance_criteria"],
        ),
        ("no-briefs.db", &["DROP TABLE business_design_briefs"]),
        // The structural gate judges only work orders a `work_order.created` event names, and
        // an event table it cannot read (absent, or holding a malformed trace) means "do not
        // judge", not "judge anyway".
        ("no-events.db", &["DROP TABLE business_canonical_events"]),
        (
            "bad-trace.db",
            &[
                "INSERT INTO business_canonical_events (event_id, event_type, event_timestamp, \
               trace, work_order_id) VALUES ('ev-garbage', 'work_order.created', \
               '2026-12-01T10:00:00+00:00', 'garbage', 'x')",
            ],
        ),
    ];
    for (name, ddl) in variants {
        let path = make_db(&exe, dir.path(), name);
        let db = Db::new(&path);
        let ids = seed(&db);
        for stmt in ddl {
            db.conn.execute(stmt, []).unwrap();
        }
        drop(db);
        let (compared, errors, _) = compare(&exe, &path, &ids);
        eprintln!("{name}: {compared} compared, {errors} refused by both");
        assert!(compared + errors > 100, "{name}");
    }
}

#[test]
fn structure_check_survives_a_missing_task_table_like_python() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    let path = make_db(&exe, dir.path(), "no-tasks.db");
    let db = Db::new(&path);
    let ids = seed(&db);
    db.conn.execute("DROP TABLE business_tasks", []).unwrap();
    drop(db);
    // Every preview reads tasks first, so Python raises for all of them and so must the port;
    // what is compared is that neither side silently passes.
    let (compared, errors, _) = compare(&exe, &path, &ids);
    assert!(
        errors > 100 && compared <= 1,
        "{compared} compared, {errors} refused"
    );
}

const PY_STRUCTURE: &str = r#"
import json, sys
from pathlib import Path
from core.work_orders.structural_invariants import check_structure

db = Path(sys.argv[1])
out = {}
for i in json.loads(sys.argv[2]):
    try:
        out[i] = [v.message for v in check_structure(i, db_path=db)]
    except Exception as e:
        out[i] = {"__error__": type(e).__name__}
sys.stdout.reconfigure(encoding="utf-8")
print(json.dumps(out))
"#;

/// `check_structure` itself, not only through the preview: the preview reads the task table
/// first, so it never reaches the "could not be evaluated" voice or a work order that has an
/// event and no row.
#[test]
fn structural_invariants_match_python_directly() {
    let Some(exe) = common::usable_python() else {
        return;
    };
    let dir = tempfile::tempdir().unwrap();
    for (name, ddl) in [
        ("head.db", None),
        ("no-tasks.db", Some("DROP TABLE business_tasks")),
        (
            "no-work-orders.db",
            Some("ALTER TABLE business_work_orders RENAME TO wo_renamed"),
        ),
    ] {
        let path = make_db(&exe, dir.path(), name);
        let db = Db::new(&path);
        let mut ids = seed(&db);
        // An event that names a work order that has no row.
        db.created_event("ghost", "{\"work_order_id\": \"ghost\"}");
        ids.push("ghost".to_string());
        if let Some(ddl) = ddl {
            db.conn.execute(ddl, []).unwrap();
        }
        drop(db);
        let want: Value = serde_json::from_str(
            &common::py(
                &exe,
                PY_STRUCTURE,
                &[
                    path.to_str().unwrap(),
                    &serde_json::to_string(&ids).unwrap(),
                ],
            )
            .expect("python structure"),
        )
        .unwrap();
        let conn = Connection::open(&path).unwrap();
        let (mut judged, mut unevaluated) = (0, 0);
        for id in &ids {
            let got = structure_violations(&conn, id);
            let w = &want[id];
            match (w.get("__error__"), got) {
                (Some(_), Err(_)) => {}
                (None, Ok(v)) => {
                    assert_eq!(json!(v), *w, "{name}: {id}");
                    judged += usize::from(!v.is_empty());
                    unevaluated +=
                        usize::from(v.iter().any(|m| m.contains("could not be evaluated")));
                }
                (w, g) => panic!("{name}: {id}: python {w:?} rust {g:?}"),
            }
        }
        match name {
            "head.db" => assert!(judged > 3, "{judged} violations reached"),
            "no-tasks.db" => assert!(unevaluated > 3, "{unevaluated} unevaluated"),
            _ => assert!(unevaluated > 3, "{unevaluated} unevaluated"),
        }
    }
}
