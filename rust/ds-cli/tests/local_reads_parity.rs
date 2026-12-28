//! `ds-rs ds` against the Python `ds`, for the flag-free local reads it answers: `pulse`,
//! `grader profiles`, `eval baseline`, `mcp token`, `mcp client list`, `verified-run
//! capabilities`.
//!
//! Each scenario builds a home (a migrated authority, files, SQL, an environment), runs the
//! port through the real binary and compares stdout and the exit code with what Python's `ds`
//! printed for the same home when the fixture was recorded (`rust/tools/regen-golden.sh`,
//! reference `tools/ds_reference.py`). A scenario marked `declines` must make the port exit 78
//! with nothing on stdout, nothing written, and Python's answer is then the one that stands.
//! Line endings are folded to `\n`: the byte-for-byte check, `\r\n` included, is
//! `tests/install_checks/test_ds_rust_routing_local_reads.py`, which runs both live.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::Command;

use ds_golden::{assert_same, golden};
use serde_json::{json, Value};

const BIN: &str = env!("CARGO_BIN_EXE_ds-rs");

fn text(s: &str) -> Value {
    json!({ "text": s })
}

fn doc(v: Value) -> Value {
    text(&v.to_string())
}

fn hex(bytes: &[u8]) -> Value {
    json!({ "hex": bytes.iter().map(|b| format!("{b:02x}")).collect::<String>() })
}

struct Scenario(Value);

fn scenario(name: &str, words: &str) -> Scenario {
    Scenario(json!({"name": name, "words": words, "files": {}, "sql": [], "env": {}, "delete": []}))
}

impl Scenario {
    fn file(mut self, path: &str, content: Value) -> Self {
        self.0["files"][path] = content;
        self
    }
    fn sql(mut self, statement: &str) -> Self {
        self.0["sql"].as_array_mut().unwrap().push(json!(statement));
        self
    }
    fn env(mut self, name: &str, value: &str) -> Self {
        self.0["env"][name] = json!(value);
        self
    }
    fn delete(mut self, path: &str) -> Self {
        self.0["delete"].as_array_mut().unwrap().push(json!(path));
        self
    }
    /// Names a value Python prints that differs run to run or host to host; the reference
    /// (`tools/ds_reference.py::normalize`) replaces it, and `normalize_host_backend` does the
    /// same to this side's output. Kinds: `minted_token`, `interpreter`, `host_backend`.
    fn volatile(mut self, kind: &str) -> Self {
        self.0["volatile"] = json!([kind]);
        self
    }
    /// The port is expected to decline (exit 78) here.
    fn declines(mut self) -> Self {
        self.0["declines"] = json!(true);
        self
    }
}

const PULSE: &str = "h/meta/pulse-latest.json";
const TOKENS: &str = "h/state/mcp-token.json";

fn full() -> Value {
    json!({
        "schema_version": 1, "health": "ATTENTION", "timestamp": "2026-03-01T10:00:00+00:00",
        "stale_branches": 3, "overdue_milestones": 0, "open_prs": 12, "pending_drafts": 1,
        "stale_agents": 2, "degraded_skills": 5, "escalations": 4, "ci_status": "success"
    })
}

fn with(mut base: Value, extra: Value) -> Value {
    for (k, v) in extra.as_object().unwrap() {
        base[k] = v.clone();
    }
    base
}

fn pulse_scenarios() -> Vec<Scenario> {
    let p = |name: &str, content: Value| scenario(name, "pulse").file(PULSE, content);
    vec![
        scenario("no pulse recorded", "pulse"),
        p("an empty object", doc(json!({}))),
        p("invalid JSON", text("{not json")),
        p("an empty file", text("")),
        p("every counter", doc(full())),
        p(
            "zeros and nulls are not printed",
            doc(with(
                full(),
                json!({"stale_branches": 0, "open_prs": null, "pending_drafts": "", "escalations": []}),
            )),
        ),
        p(
            "no health",
            doc(json!({"timestamp": "2026-03-01T10:00:00Z", "open_prs": 1})),
        ),
        p("health null", doc(with(full(), json!({"health": null})))),
        p("health a number", doc(with(full(), json!({"health": 7})))),
        p(
            "counters of other types",
            text(
                r#"{"health":"H","stale_branches":1.5,"open_prs":true,"pending_drafts":["a","b"],
                "stale_agents":{"x":1,"y":[null,2.0]},"escalations":1e16,"degraded_skills":1e-5}"#,
            ),
        ),
        p(
            "a long number",
            text(r#"{"health": "X", "open_prs": 123456789012345678901234567890}"#),
        ),
        p(
            "an unfinished run",
            doc(with(
                full(),
                json!({"attempted_at": "2026-03-01T10:05:00+00:00"}),
            )),
        ),
        p(
            "an older attempt is finished",
            doc(with(
                full(),
                json!({"attempted_at": "2026-03-01T09:00:00+00:00"}),
            )),
        ),
        p(
            "an attempt and no collection",
            doc(json!({"health": "UNKNOWN", "attempted_at": "2026-03-01T10:05:00Z"})),
        ),
        p(
            "an attempt and an empty collection",
            doc(json!({"health": "U", "attempted_at": "2026-03-01T10:05:00", "timestamp": ""})),
        ),
        p(
            "a naive attempt beside an aware collection",
            doc(with(
                full(),
                json!({"attempted_at": "2026-03-01T10:00:01", "timestamp": "2026-03-01T10:00:00+00:00"}),
            )),
        ),
        p(
            "offsets decide which is newer",
            doc(with(
                full(),
                json!({"attempted_at": "2026-03-01T11:30:00+02:00", "timestamp": "2026-03-01T10:00:00+00:00"}),
            )),
        ),
        p(
            "fractional seconds",
            doc(with(
                full(),
                json!({"attempted_at": "2026-03-01T10:00:00.000001", "timestamp": "2026-03-01T10:00:00"}),
            )),
        ),
        p(
            "equal times",
            doc(with(
                full(),
                json!({"attempted_at": "2026-03-01T10:00:00Z", "timestamp": "2026-03-01T10:00:00+00:00"}),
            )),
        ),
        p(
            "an attempt that is not text",
            doc(with(full(), json!({"attempted_at": 5}))),
        ),
        p(
            "an empty attempt",
            doc(with(full(), json!({"attempted_at": ""}))),
        ),
        p(
            "schema version true",
            doc(with(full(), json!({"schema_version": true}))),
        ),
        p(
            "schema version zero",
            doc(with(full(), json!({"schema_version": 0}))),
        ),
        p(
            "a leap day",
            doc(with(
                full(),
                json!({"attempted_at": "2024-02-29T23:59:59.5-12:00", "timestamp": "2024-03-01T11:59:59+00:00"}),
            )),
        ),
        p(
            "a duplicate key keeps the last value",
            text(r#"{"health": "A", "open_prs": 1, "health": "B"}"#),
        ),
        // Declined: Python raises, or its answer needs something the port does not carry.
        p(
            "a newer schema",
            doc(with(full(), json!({"schema_version": 2}))),
        )
        .declines(),
        p(
            "a string schema version",
            doc(with(full(), json!({"schema_version": "1"}))),
        )
        .declines(),
        p(
            "a float schema version",
            text(r#"{"health": "H", "schema_version": 1.0}"#),
        )
        .declines(),
        p("a list", text("[1, 2]")).declines(),
        p("not UTF-8", hex(b"{\"health\": \"\xff\"}")).declines(),
        p(
            "non-ASCII text",
            doc(with(full(), json!({"health": "\u{c9}T\u{c9}"}))),
        )
        .declines(),
        p(
            "a time spelled another way",
            doc(with(full(), json!({"attempted_at": "2026-03-01 10:05:00"}))),
        )
        .declines(),
        p(
            "a time that is not a time",
            doc(with(full(), json!({"attempted_at": "soon"}))),
        )
        .declines(),
        p(
            "an unreadable collection beside an attempt",
            doc(with(
                full(),
                json!({"attempted_at": "2026-03-01T10:05:00Z", "timestamp": "later"}),
            )),
        )
        .declines(),
        scenario("no authority", "pulse")
            .delete("h/state/studio.db")
            .declines(),
    ]
}

fn grader_scenarios() -> Vec<Scenario> {
    let g = |name: &str| scenario(name, "grader profiles");
    let config = |name: &str, content: Value| {
        g(name)
            .file("grader.json", content)
            .env("DS_GRADER_PROFILE_CONFIG", "{HOME}/grader.json")
    };
    let cfg = json!({
        "default": {"provider_id": "cfg-default", "command": "cfgcmd", "model_id": "m-1"},
        "quality": {"provider_id": "q", "model_id": null},
        "migration": {"command": "only-command"},
        "completion": {}
    });
    vec![
        g("the built-in default"),
        g("one env override").env("DS_GRADER_PROFILE_QUALITY", "codex exec --json"),
        g("every env override")
            .env("DS_GRADER_PROFILE_COMPLETION", "a 1")
            .env("DS_GRADER_PROFILE_CORRECTNESS", "b")
            .env("DS_GRADER_PROFILE_QUALITY", "c --x")
            .env("DS_GRADER_PROFILE_MIGRATION", "d\te")
            .env("DS_GRADER_PROFILE_FALSIFICATION", "f"),
        g("blanks only").env("DS_GRADER_PROFILE_COMPLETION", "   "),
        g("an empty value is unset").env("DS_GRADER_PROFILE_COMPLETION", ""),
        g("quoted words").env("DS_GRADER_PROFILE_MIGRATION", "'my tool' \"x y\" z\\ w"),
        config("the config file", doc(cfg.clone())),
        config(
            "only a default",
            doc(json!({"default": {"provider_id": "d"}})),
        ),
        config(
            "null and nested values",
            doc(
                json!({"default": {"provider_id": ["a", {"b": 1.5}], "command": null, "model_id": "\u{e9}"}}),
            ),
        ),
        config("env beats the config", doc(cfg)).env("DS_GRADER_PROFILE_QUALITY", "winner"),
        g("a config file that is not there").env("DS_GRADER_PROFILE_CONFIG", "{HOME}/absent.json"),
        g("a config file that is a directory").env("DS_GRADER_PROFILE_CONFIG", "{HOME}/h"),
        config("invalid JSON", text("{nope")),
        config("a list", text("[1]")),
        config("empty", text("")),
        config("a BOM", hex(b"\xef\xbb\xbf{}")),
        config(
            "a repeated key",
            text(r#"{"default": {"provider_id": "a", "provider_id": "b"}}"#),
        ),
        g("the stub")
            .env("DS_GRADER_STUB", "{HOME}/stub.py")
            .volatile("interpreter")
            .declines(),
        g("an env value shlex rejects")
            .env("DS_GRADER_PROFILE_QUALITY", "'open")
            .declines(),
        config(
            "an entry that is not an object",
            doc(json!({"default": ["x"]})),
        )
        .declines(),
        config(
            "a role entry that is a string",
            doc(json!({"quality": "x", "default": {}})),
        )
        .declines(),
        config("not UTF-8", hex(b"{\"default\": {\"command\": \"\xff\"}}")).declines(),
    ]
}

const INSERT: &str = "INSERT INTO ds_eval_baselines (eval_id, version, baseline_score, \
     last_run_score, last_run_at, regression_flag, regression_threshold, run_count, \
     last_updated_at) VALUES ";

fn eval_scenarios() -> Vec<Scenario> {
    let e = |name: &str| scenario(name, "eval baseline");
    vec![
        e("no baselines"),
        e("several, in eval and version order")
            .sql(&format!("{INSERT}('b-eval','1.0.0',0.85,0.9,'2026-03-01 10:00:00',0,0.1,3,'t')"))
            .sql(&format!("{INSERT}('a-eval','2.0.0',1.0,1e-07,NULL,1,0.1,1,'t')"))
            .sql(&format!("{INSERT}('a-eval','1.0.0',0.30000000000000004,123456789.12345679,'t',0,1e22,0,'\u{e9}\u{4e2d}')"))
            .sql(&format!("{INSERT}('c-eval','1.0.0',0,1,'x',0,0.1,4611686018427387904,'y')")),
        e("no table").sql("DROP TABLE ds_eval_baselines"),
        e("an empty file").file("h/state/studio.db", text("")),
        e("not a database").file("h/state/studio.db", text(&"not sqlite".repeat(50))),
        e("text that is not UTF-8")
            .sql(&format!("{INSERT}(CAST(x'ff' AS TEXT),'1',1,1,'x',0,0.1,1,'x')")),
        e("a blob value")
            .sql(&format!("{INSERT}('blob','1',1,1,x'00ff',0,0.1,1,'x')"))
            .declines(),
        e("no authority file").delete("h/state/studio.db").declines(),
    ]
}

fn mcp_scenarios() -> Vec<Scenario> {
    let clients = json!({
        "schema_version": 2, "token": "root-token-value",
        "clients": {
            "zeta": {"token_hash": "deadbeef", "capabilities": ["work_order:close", "work_order:start"],
                     "created_at": "2026-03-01T10:00:00+00:00"},
            "alpha": {"token_hash": "cafe", "capabilities": [], "created_at": "c",
                      "rotated_at": "2026-03-02T10:00:00+00:00"},
            "\u{e9}t\u{e9}": {"capabilities": ["x"], "n": 1.5, "nested": {"b": null, "a": [1, {}]}}
        }
    });
    let t = |name: &str, content: Value| scenario(name, "mcp token").file(TOKENS, content);
    let l = |name: &str, content: Value| scenario(name, "mcp client list").file(TOKENS, content);
    vec![
        t("token: a stored token", doc(clients.clone())),
        t("token: only a token", doc(json!({"token": "t0k-_-en"}))),
        t(
            "token: non-ASCII",
            doc(json!({"token": "t\u{f6}k\u{1f600}"})),
        ),
        t(
            "token: a repeated key",
            text(r#"{"token": "first", "token": "second"}"#),
        ),
        scenario("list: no file", "mcp client list"),
        l("list: invalid JSON", text("{oops")),
        l("list: a list", text("[1]")),
        l("list: no clients key", doc(json!({"token": "t"}))),
        l("list: empty clients", doc(json!({"clients": {}}))),
        l("list: clients", doc(clients)),
        l(
            "list: a v1 file",
            doc(json!({"schema_version": 1, "token": "t"})),
        ),
        scenario("token: no file", "mcp token")
            .volatile("minted_token")
            .declines(),
        t("token: empty token", doc(json!({"token": ""})))
            .volatile("minted_token")
            .declines(),
        t("token: not text", doc(json!({"token": 5})))
            .volatile("minted_token")
            .declines(),
        t("token: invalid JSON", text("{x"))
            .volatile("minted_token")
            .declines(),
        t("token: not UTF-8", hex(b"{\"token\": \"\xff\"}"))
            .volatile("minted_token")
            .declines(),
        l("list: not UTF-8", hex(b"{\"clients\": {\"\xff\": {}}}")).declines(),
        l("list: clients a list", doc(json!({"clients": ["a"]}))).declines(),
        l("list: clients null", doc(json!({"clients": null}))).declines(),
        l(
            "list: a record that is a string",
            doc(json!({"clients": {"a": "x"}})),
        )
        .declines(),
    ]
}

fn verified_scenarios() -> Vec<Scenario> {
    vec![scenario("capabilities", "verified-run capabilities").volatile("host_backend")]
}

/// A home for the scenario, laid out as `tools/ds_reference.py` lays it out.
fn build(root: &Path, s: &Value) {
    std::fs::create_dir_all(root.join("userprofile")).unwrap();
    let db = root.join("h/state/studio.db");
    std::fs::create_dir_all(db.parent().unwrap()).unwrap();
    ds_golden::rust_bootstrap(&db);
    if let Some(statements) = s["sql"].as_array().filter(|a| !a.is_empty()) {
        let conn = rusqlite::Connection::open(&db).unwrap();
        for statement in statements {
            conn.execute(statement.as_str().unwrap(), []).unwrap();
        }
    }
    for (relative, spec) in s["files"].as_object().unwrap() {
        let path = root.join(relative);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let bytes = match spec.get("hex") {
            Some(h) => (0..h.as_str().unwrap().len() / 2)
                .map(|i| u8::from_str_radix(&h.as_str().unwrap()[2 * i..2 * i + 2], 16).unwrap())
                .collect(),
            None => spec["text"].as_str().unwrap().as_bytes().to_vec(),
        };
        std::fs::write(path, bytes).unwrap();
    }
    for relative in s["delete"].as_array().unwrap() {
        std::fs::remove_file(root.join(relative.as_str().unwrap())).unwrap();
    }
}

fn files_under(root: &Path) -> BTreeMap<String, Vec<u8>> {
    fn walk(dir: &Path, root: &Path, out: &mut BTreeMap<String, Vec<u8>>) {
        for entry in std::fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                // A directory counts too: Python creates `meta/` just by looking for a pulse.
                let name = path
                    .strip_prefix(root)
                    .unwrap()
                    .to_string_lossy()
                    .replace('\\', "/");
                out.insert(format!("{name}/"), Vec::new());
                walk(&path, root, out);
            } else {
                let name = path
                    .strip_prefix(root)
                    .unwrap()
                    .to_string_lossy()
                    .replace('\\', "/");
                if !name.ends_with("-wal") && !name.ends_with("-shm") {
                    out.insert(name, std::fs::read(&path).unwrap());
                }
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(root, root, &mut out);
    out
}

/// Run the port on the scenario: its stdout with line endings folded, its exit code, and what
/// it left in the home (`created`, `changed`), the shape `tools/ds_reference.py` records.
fn run_port(s: &Value, dir: &Path) -> Value {
    let root = dir.join(
        s["name"]
            .as_str()
            .unwrap()
            .replace(|c: char| !c.is_alphanumeric(), "_"),
    );
    build(&root, s);
    let before = files_under(&root);
    let mut cmd = Command::new(BIN);
    cmd.current_dir(&root)
        .env_clear()
        .env("HOME", root.join("userprofile"))
        .env("USERPROFILE", root.join("userprofile"))
        .env(
            "SystemRoot",
            std::env::var("SystemRoot").unwrap_or_default(),
        )
        .arg("ds")
        .arg("--home")
        .arg(root.join("h"))
        .args(s["words"].as_str().unwrap().split(' '));
    for (k, v) in s["env"].as_object().unwrap() {
        cmd.env(
            k,
            v.as_str()
                .unwrap()
                .replace("{HOME}", root.to_str().unwrap()),
        );
    }
    let out = cmd.output().unwrap();
    let after = files_under(&root);
    let mut stdout = String::from_utf8(out.stdout).unwrap().replace("\r\n", "\n");
    if s["volatile"] == json!(["host_backend"]) {
        stdout = normalize_host_backend(&stdout);
    }
    json!({
        "name": s["name"],
        "stdout": stdout,
        "code": out.status.code().unwrap(),
        "created": after.keys().filter(|k| !before.contains_key(*k)).collect::<Vec<_>>(),
        "changed": before.iter().filter(|(k, v)| after.get(*k).is_some_and(|a| a != *v))
            .map(|(k, _)| k).collect::<Vec<_>>(),
    })
}

/// The `host_backend` rule of `tools/ds_reference.py` applied to this side's output: the document
/// must name the host's default isolation backend (`wsl` on Windows, `docker` elsewhere) in its
/// two defaults, and `provider_capabilities.claude` must be that backend's matrix; those three
/// fields then read "<host backend>", exactly as in the reference. Anything else stays as
/// printed, so a document that does not carry the host's backend fails the comparison.
fn normalize_host_backend(stdout: &str) -> String {
    let backend = if cfg!(windows) { "wsl" } else { "docker" };
    let mut doc: Value = serde_json::from_str(stdout).unwrap();
    let data = &mut doc["data"];
    let caps = data["provider_capabilities"].clone();
    if data["default_provider_isolation"] != json!(backend)
        || data["default_check_isolation"] != json!(backend)
        || caps["claude"] != caps[format!("claude_{backend}")]
    {
        return stdout.to_string();
    }
    data["default_provider_isolation"] = json!("<host backend>");
    data["default_check_isolation"] = json!("<host backend>");
    data["provider_capabilities"]["claude"] = json!("<host backend>");
    let pretty = serde_json::to_string_pretty(&doc).unwrap();
    assert!(pretty.is_ascii(), "the capabilities document is ASCII");
    format!("{pretty}\n")
}

fn compare(group: &str, scenarios: Vec<Scenario>) {
    let inputs: Vec<Value> = scenarios.into_iter().map(|s| s.0).collect();
    let want = golden(
        env!("CARGO_MANIFEST_DIR"),
        group,
        &json!(inputs),
        |py: &ds_golden::Python| {
            let list = tempfile::NamedTempFile::new().unwrap();
            std::fs::write(list.path(), json!(inputs).to_string()).unwrap();
            let reference = repo().join("rust/ds-cli/tools/ds_reference.py");
            let answer = py.script(
                reference.to_str().unwrap(),
                &[list.path().to_str().unwrap()],
            );
            serde_json::from_str(&answer).unwrap()
        },
    );
    let dir = tempfile::tempdir().unwrap();
    let mut got = Vec::new();
    for (s, expected) in inputs.iter().zip(want.as_array().unwrap()) {
        assert_eq!(expected["name"], s["name"]);
        let name = s["name"].as_str().unwrap();
        let ran = run_port(s, dir.path());
        if s.get("declines") == Some(&json!(true)) {
            assert_eq!(
                (
                    &ran["code"],
                    ran["stdout"].as_str().unwrap(),
                    &ran["created"],
                    &ran["changed"]
                ),
                (&json!(78), "", &json!([]), &json!([])),
                "{group}/{name}: the port must decline before printing or writing"
            );
            got.push(expected.clone());
        } else {
            assert_ne!(ran["code"], json!(78), "{group}/{name}: the port declined");
            got.push(ran);
        }
    }
    assert_same(&json!(got), &want, group);
}

fn repo() -> PathBuf {
    ds_golden::repo_root()
}

#[test]
fn pulse() {
    compare("local_reads_pulse", pulse_scenarios());
}

#[test]
fn grader_profiles() {
    compare("local_reads_grader", grader_scenarios());
}

#[test]
fn eval_baseline() {
    compare("local_reads_eval", eval_scenarios());
}

#[test]
fn mcp_reads() {
    compare("local_reads_mcp", mcp_scenarios());
}

/// The document depends on the host (`wsl` on Windows, `docker` elsewhere); the three fields
/// that carry it are checked against the host and compared as "<host backend>", so one fixture
/// serves every platform. Both backends' own values are pinned by the unit tests in
/// `compat/verified.rs` and, live, by the router test on each platform.
#[test]
fn verified_run_capabilities() {
    compare("local_reads_verified_run", verified_scenarios());
}

fn capabilities_doc(default: &str, claude: &str) -> String {
    let matrices = json!({"claude_wsl": {"m": "wsl"}, "claude_docker": {"m": "docker"}});
    let mut caps = matrices.clone();
    caps["claude"] = matrices[format!("claude_{claude}")].clone();
    let doc = json!({"data": {
        "default_provider_isolation": default,
        "default_check_isolation": default,
        "provider_capabilities": caps,
    }});
    serde_json::to_string_pretty(&doc).unwrap() + "\n"
}

/// The normaliser must only fold a document that carries the host's backend; one that carries
/// the other backend, or a matrix of the wrong backend, stays as printed and fails the compare.
#[test]
fn only_a_document_with_the_hosts_backend_is_normalised() {
    let (host, other) = if cfg!(windows) {
        ("wsl", "docker")
    } else {
        ("docker", "wsl")
    };
    let folded = normalize_host_backend(&capabilities_doc(host, host));
    assert!(folded.contains("<host backend>") && !folded.contains("\"wsl\": {\n"));
    for wrong in [
        capabilities_doc(other, other),
        capabilities_doc(host, other),
    ] {
        assert_eq!(normalize_host_backend(&wrong), wrong);
    }
}
