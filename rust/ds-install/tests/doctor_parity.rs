//! Parity between the file-reading checks of `ds doctor` (`core/health/doctor_checks.py`) and
//! `ds_install::doctor`.
//!
//! Each scenario is a tree and a list of steps. Python runs them (`tools/doctor_reference.py`,
//! recorded into `tests/golden/doctor_*.json` by `rust/tools/regen-golden.sh`) and the port runs
//! them on a copy of the same tree. Compared: the value each check returned and, for
//! `retire_studio_hooks`, the settings file afterwards. A step marked `declines` is one the port
//! must hand to Python (it writes nothing); where Python raises, the port must decline too.

mod common;

use std::fs;
use std::path::Path;

use common::{at, build, root_of};
use ds_golden::golden;
use ds_install::doctor::{
    dispatcher_hooks_present, failed_events, retire_studio_hooks, stale_dbs, version_current,
};
use ds_install::Declined;
use serde_json::{json, Value};

const REFERENCE: &str = include_str!("../tools/doctor_reference.py");

type Scenario = (&'static str, Value, Vec<Value>);

fn dispatcher(claude: &str) -> Value {
    json!({"fn": "dispatcher", "claude": claude})
}

fn retire(claude: &str) -> Value {
    json!({"fn": "retire", "claude": claude})
}

fn declines(mut step: Value) -> Value {
    step["declines"] = json!(true);
    step
}

fn settings(body: &str) -> Value {
    json!({"files": {"c/settings.json": body}, "dirs": []})
}

/// A settings file with other files beside it (`@ROOT@` is the root).
fn settings_with(body: &str, files: &[(&str, &str)]) -> Value {
    let mut all = serde_json::Map::new();
    all.insert("c/settings.json".into(), json!(body));
    for (name, text) in files {
        all.insert((*name).into(), json!(text));
    }
    json!({"files": all, "dirs": []})
}

/// The `python -c` command the first installer wrote (`hooks/hooks.json`, `04c4fe67`).
fn one_liner(var: &str, path: &str, args: &str) -> String {
    format!(
        "python -c \"import os,pathlib,runpy,sys; root=pathlib.Path(os.environ.get('CLAUDE_PLUGIN_ROOT') or os.getcwd()).resolve(); {var}=next((p/{path} for p in (root,*root.parents) if (p/{path}).is_file()),None); sys.argv=[str({var}){args}]; (runpy.run_path(str({var}),run_name='__main__') if {var} else None); sys.exit(0)\""
    )
}

fn hooks_json(command: &str) -> String {
    format!(
        r#"{{"hooks": {{"UserPromptSubmit": [{{"hooks": [{{"type": "command", "command": {}}}]}}]}}}}"#,
        serde_json::to_string(command).unwrap()
    )
}

fn dispatcher_scenarios(s: &mut Vec<Scenario>) {
    let step = || vec![dispatcher("@/c")];
    s.push((
        "dispatcher_no_settings",
        json!({"files": {}, "dirs": ["c"]}),
        step(),
    ));
    for (name, marker) in [
        ("backslash", "python @ROOT@\\c\\hooks\\dispatch\\hooks.py"),
        ("slash", "python @ROOT@/c/hooks/dispatch/hooks.py"),
        ("runtime", "python runtime/dispatch/hooks.py"),
        ("module", "python -m runtime.dispatch.hooks"),
        (
            "quoted",
            &one_liner("dispatcher", "'runtime'/'dispatch'/'hooks.py'", ",'Stop'"),
        ),
        (
            "emitter_module",
            "C:\\app\\python.exe -I -X utf8 -m emitters.claude_code.run UserPromptSubmit",
        ),
        ("emitter_path", "python /x/emitters/claude_code/run.py Stop"),
        (
            "emitter_other_module",
            "python -m emitters.claude_code.other",
        ),
        ("other", "python something_else.py"),
    ] {
        s.push((
            Box::leak(format!("dispatcher_marker_{name}").into_boxed_str()),
            settings(&hooks_json(marker)),
            step(),
        ));
    }
    // What a user writes that only mentions a Studio name is not Studio's.
    for (name, command) in [
        ("a_quoted_mention", "echo 'see -m emitters.claude_code.run docs'"),
        ("a_longer_module", "python -m emitters.claude_code.runner"),
        ("a_module_with_a_suffix", "python -m emitters.claude_code.run_all"),
        ("a_submodule", "python -m emitters.claude_code.run.sub"),
        ("the_dispatcher_submodule", "python -m runtime.dispatch.hooks.extra"),
        ("a_look_alike_directory", "python /srv/myemitters/claude_code/run.py"),
        ("a_longer_file_name", "python /x/hooks/dispatch/hooks.py.bak"),
        ("another_program", "node /x/hooks/dispatch/hooks.py"),
        ("the_script_is_the_users", "python mine.py -m runtime.dispatch.hooks"),
        ("a_one_liner_without_runpy", "python -c \"print('emitters'/'claude_code'/'run.py')\""),
        ("a_one_liner_on_a_look_alike", "python -c \"import runpy; runpy.run_path(str(p/'myemitters'/'claude_code'/'run.py'))\""),
        (
            "a_comment_with_an_apostrophe_does_not_hide_the_next_line",
            "python -m runtime.dispatch.hooks Stop # don't\nnotify-send mine\n# it's done",
        ),
        (
            "a_bare_carriage_return_separates_the_users_command",
            "python -m runtime.dispatch.hooks Stop\rnotify-send mine",
        ),
        ("a_script_path_with_a_trailing_slash", "python /x/emitters/claude_code/run.py/ Stop"),
    ] {
        s.push((
            Box::leak(format!("dispatcher_user_hook_{name}").into_boxed_str()),
            settings(&hooks_json(command)),
            step(),
        ));
    }
    // A script called hooks/run.py is Studio's only under the config root, and only when the file
    // is gone or is the old installer's copy.
    for (name, command) in [
        (
            "a_project_script",
            "python /home/runner/myproject/hooks/run.py Stop",
        ),
        (
            "a_tilde_project_script",
            "python ~/myproject/hooks/run.py Stop",
        ),
        ("a_git_hooks_script", "python3 /srv/app/.git/hooks/run.py"),
        ("a_relative_script", "python hooks/run.py"),
        (
            "a_chain_with_a_semicolon",
            "python -m emitters.claude_code.run Stop ; ~/bin/mine.sh",
        ),
        (
            "a_chain_with_and",
            "python -m emitters.claude_code.run Stop && ~/bin/mine.sh",
        ),
        (
            "a_chain_with_or",
            "python -m emitters.claude_code.run Stop || ~/bin/mine.sh",
        ),
        (
            "a_pipe",
            "python -m emitters.claude_code.run Stop | ~/bin/mine.sh",
        ),
        (
            "a_background",
            "python -m emitters.claude_code.run Stop & ~/bin/mine.sh",
        ),
        (
            "a_redirect",
            "python -m emitters.claude_code.run Stop > ~/stop.log",
        ),
        (
            "a_user_command_first",
            "~/bin/mine.sh && python -m emitters.claude_code.run Stop",
        ),
        (
            "a_substitution",
            "python -m emitters.claude_code.run $(~/bin/mine.sh)",
        ),
        (
            "a_later_positional",
            "python user.py emitters/claude_code/run.py",
        ),
        (
            "an_edited_one_liner",
            &one_liner("emitter", "'emitters'/'claude_code'/'run.py'", ",'Stop'")
                .replace("sys.exit(0)", "os.system('rm -rf ~/x')"),
        ),
        (
            "a_one_liner_comment",
            "python -c \"import runpy; runpy.run_path('mine.py') # 'dispatch'/'hooks.py'\"",
        ),
        (
            "an_escaped_quote_hides_a_chain",
            "python -m runtime.dispatch.hooks \\\" ; ~/bin/mine.sh \\\"",
        ),
        (
            "an_escaped_single_quote_hides_a_chain",
            "python -m runtime.dispatch.hooks \\' ; ~/bin/mine.sh \\'",
        ),
        (
            "a_substitution_in_double_quotes",
            "python -m runtime.dispatch.hooks \"$(~/bin/mine.sh)\"",
        ),
        (
            "a_backtick_in_double_quotes",
            "python -m runtime.dispatch.hooks \"`~/bin/mine.sh`\"",
        ),
        (
            "an_unclosed_quote_hides_a_chain",
            "python -m runtime.dispatch.hooks \"Stop ; ~/bin/mine.sh",
        ),
        (
            "an_edited_one_liner_with_trailing_code",
            &one_liner("emitter", "'emitters'/'claude_code'/'run.py'", ",'Stop'")
                .replace("sys.exit(0)", "sys.exit(0); mine()"),
        ),
        (
            "a_native_command_elsewhere",
            "/usr/local/bin/ds-enqueue PostToolUse",
        ),
        (
            "a_native_command_with_other_arguments",
            "/x/runtime/hooks/enqueue-native/target/release/ds-enqueue Stop extra",
        ),
        (
            "a_native_command_chained",
            "/x/runtime/hooks/enforce-native/target/release/ds-enforce && ~/bin/mine.sh",
        ),
    ] {
        s.push((
            Box::leak(format!("dispatcher_user_hook_{name}").into_boxed_str()),
            settings(&hooks_json(command)),
            step(),
        ));
    }
    let signed = "#!/usr/bin/env python3\n\"\"\"Spool emitter for Claude Code hooks.\n\"\"\"\n";
    let stub = "# dream-studio retired hook stub\nraise SystemExit(0)\n";
    let mine = "#!/usr/bin/env python3\nprint('mine')\n";
    let own = hooks_json("python @ROOT@/c/hooks/run.py Stop");
    let own_slash = hooks_json("python @ROOT@/c/hooks/run.py/ Stop");
    let other = hooks_json("python @ROOT@/other/hooks/dispatch/hooks.py Stop");
    for (name, body, files) in [
        (
            "config_root_copy_with_its_signature",
            &own,
            vec![("c/hooks/run.py", signed)],
        ),
        (
            "config_root_copy_that_is_a_stub",
            &own,
            vec![("c/hooks/run.py", stub)],
        ),
        ("config_root_copy_gone", &own, vec![]),
        (
            "another_roots_copy_with_its_signature",
            &other,
            vec![(
                "other/hooks/dispatch/hooks.py",
                "\"\"\"Tool-agnostic hook event dispatcher.\"\"\"\n",
            )],
        ),
    ] {
        s.push((
            Box::leak(format!("dispatcher_studio_hook_{name}").into_boxed_str()),
            settings_with(body, &files),
            step(),
        ));
    }
    for (name, body, files) in [
        (
            "config_root_file_that_is_the_users",
            &own,
            vec![("c/hooks/run.py", mine)],
        ),
        (
            "another_roots_file_that_is_the_users",
            &other,
            vec![("other/hooks/dispatch/hooks.py", mine)],
        ),
        ("another_roots_file_that_is_gone", &other, vec![]),
        (
            "config_root_file_that_only_quotes_the_signature",
            &own,
            vec![(
                "c/hooks/run.py",
                "# the old copy said \"\"\"Spool emitter for Claude Code hooks.\"\"\"\nprint('mine')\n",
            )],
        ),
        (
            "config_root_file_whose_docstring_is_not_first",
            &own,
            vec![(
                "c/hooks/run.py",
                "import os\n\"\"\"Spool emitter for Claude Code hooks.\"\"\"\n",
            )],
        ),
        (
            "config_root_file_with_the_stub_marker_later",
            &own,
            vec![("c/hooks/run.py", "import os\n# dream-studio retired hook stub\n")],
        ),
        (
            "config_root_run_py_is_a_directory",
            &own,
            vec![("c/hooks/run.py/__main__.py", "print('an app')\n")],
        ),
        (
            "config_root_run_py_with_a_trailing_slash",
            &own_slash,
            vec![("c/hooks/run.py", signed)],
        ),
        (
            "config_root_file_that_is_only_a_shebang",
            &own,
            vec![("c/hooks/run.py", "#!/usr/bin/env python3")],
        ),
    ] {
        s.push((
            Box::leak(format!("dispatcher_user_hook_{name}").into_boxed_str()),
            settings_with(body, &files),
            step(),
        ));
    }
    // The shapes Studio's installers wrote, as they are spelled on Windows and on POSIX.
    for (name, command) in [
        (
            "files_mode",
            "\"C:\\Python312\\python.exe\" \"@ROOT@/c/hooks/run.py\" Stop",
        ),
        (
            "backslash_emitter_path",
            "python C:\\x\\emitters\\claude_code\\run.py Stop",
        ),
        (
            "windows_case_variant_path",
            "python C:\\X\\Emitters\\Claude_Code\\Run.py Stop",
        ),
        (
            "drive_letter_case_variant_path",
            "python c:/x/Emitters/Claude_Code/Run.py",
        ),
        (
            "runpy_emitter",
            &one_liner("emitter", "'emitters'/'claude_code'/'run.py'", ",'Stop'"),
        ),
        (
            "runpy_enqueue",
            &one_liner("script", "'runtime'/'hooks'/'enqueue.py'", ",'PostToolUse'"),
        ),
        (
            "enforce_edit_module",
            "/opt/ds/venv/bin/python -I -X utf8 -m runtime.hooks.meta.on-edit-enforce",
        ),
        (
            "enforce_stop_module",
            "/opt/ds/venv/bin/python -I -X utf8 -m runtime.hooks.meta.on-stop-enforce",
        ),
        (
            "a_flag_that_takes_a_value",
            "python -W ignore -m runtime.dispatch.hooks",
        ),
        ("the_windows_launcher", "py -3 -m runtime.dispatch.hooks"),
        (
            "a_trailing_comment_with_an_apostrophe",
            "python -m runtime.dispatch.hooks Stop # don't",
        ),
        (
            "a_trailing_carriage_return",
            "python -m runtime.dispatch.hooks Stop\r",
        ),
        (
            "native_enqueue",
            "\"D:/repo/runtime/hooks/enqueue-native/target/release/ds-enqueue.exe\" PostToolUse",
        ),
        (
            "native_enforce",
            "/x/runtime/hooks/enforce-native/target/release/ds-enforce",
        ),
        (
            "native_windows_case_variant",
            "C:\\X\\Runtime\\Hooks\\Enforce-Native\\Target\\Release\\DS-Enforce.EXE",
        ),
    ] {
        s.push((
            Box::leak(format!("dispatcher_studio_hook_{name}").into_boxed_str()),
            settings(&hooks_json(command)),
            step(),
        ));
    }
    let cases: Vec<(&'static str, String)> = vec![
        ("other_event", r#"{"hooks": {"PreToolUse": [{"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("not_json", "{not json".into()),
        ("empty_file", String::new()),
        ("top_level_list", "[]".into()),
        ("top_level_string", r#""hooks""#.into()),
        ("no_hooks_key", "{}".into()),
        ("hooks_is_a_list", r#"{"hooks": []}"#.into()),
        ("hooks_is_null", r#"{"hooks": null}"#.into()),
        ("event_is_a_string", r#"{"hooks": {"UserPromptSubmit": "x"}}"#.into()),
        ("event_is_an_empty_string", r#"{"hooks": {"UserPromptSubmit": ""}}"#.into()),
        ("event_is_an_empty_object", r#"{"hooks": {"UserPromptSubmit": {}}}"#.into()),
        ("event_is_an_object", r#"{"hooks": {"UserPromptSubmit": {"a": 1}}}"#.into()),
        ("event_is_null", r#"{"hooks": {"UserPromptSubmit": null}}"#.into()),
        ("entry_is_a_string_first", r#"{"hooks": {"UserPromptSubmit": ["x", {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("match_before_a_bad_entry", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}, "x"]}}"#.into()),
        ("entry_without_hooks", r#"{"hooks": {"UserPromptSubmit": [{}, {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("entry_hooks_is_an_empty_string", r#"{"hooks": {"UserPromptSubmit": [{"hooks": ""}, {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("entry_hooks_is_a_string", r#"{"hooks": {"UserPromptSubmit": [{"hooks": "abc"}, {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("entry_hooks_is_null", r#"{"hooks": {"UserPromptSubmit": [{"hooks": null}, {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("hook_is_a_string", r#"{"hooks": {"UserPromptSubmit": [{"hooks": ["x"]}]}}"#.into()),
        ("command_is_missing", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{}]}]}}"#.into()),
        ("command_is_null", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": null}]}]}}"#.into()),
        ("command_is_a_number", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": 5}]}]}}"#.into()),
        ("number_command_before_a_match", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": 5}, {"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("null_command_before_a_match", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": null}, {"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
        ("command_is_a_list_holding_a_marker", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": ["python", "-m", "runtime.dispatch.hooks"]}]}]}}"#.into()),
        ("command_is_a_list_containing_one", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": ["python -m runtime.dispatch.hooks"]}]}]}}"#.into()),
        ("command_is_an_object_with_a_marker_key", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": {"python -m runtime.dispatch.hooks": 1}}]}]}}"#.into()),
        ("duplicate_keys_last_wins", r#"{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}, "hooks": {}}"#.into()),
        ("bom", format!("\u{feff}{}", hooks_json("python runtime/dispatch/hooks.py"))),
        ("crlf_between_tokens", hooks_json("python runtime/dispatch/hooks.py").replace(", ", ",\r\n")),
        ("unicode_in_other_strings", r#"{"note": "caf\u00e9 \ud83d\ude00", "hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.into()),
    ];
    for (name, body) in cases {
        s.push((
            Box::leak(format!("dispatcher_{name}").into_boxed_str()),
            settings(&body),
            step(),
        ));
    }
    s.push((
        "dispatcher_settings_that_is_not_utf8",
        json!({"files": {"c/settings.json": {"hex": "7b22ff227d"}}, "dirs": []}),
        step(),
    ));
    s.push((
        "dispatcher_settings_that_is_a_directory",
        json!({"files": {}, "dirs": ["c/settings.json"]}),
        step(),
    ));
    // Python reads these (NaN, a lone surrogate, deep nesting); `serde_json` does not.
    let deep = format!("{}{}", "[".repeat(300), "]".repeat(300));
    for (name, body) in [
        ("nan", r#"{"x": NaN, "hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.to_string()),
        ("lone_surrogate", r#"{"x": "\ud800", "hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.to_string()),
        ("deep_nesting", format!(r#"{{"x": {deep}, "hooks": {{"UserPromptSubmit": [{{"hooks": [{{"command": "python runtime/dispatch/hooks.py"}}]}}]}}}}"#)),
        ("huge_exponent", r#"{"x": 1e999, "hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#.to_string()),
    ] {
        s.push((
            Box::leak(format!("dispatcher_python_reads_{name}").into_boxed_str()),
            settings(&body),
            vec![declines(dispatcher("@/c"))],
        ));
    }
}

fn retire_scenarios(s: &mut Vec<Scenario>) {
    let step = || vec![retire("@/c")];
    s.push((
        "retire_removes_ours_and_keeps_the_rest",
        settings(
            r#"{
  "model": "caf\u00e9 \ud83d\ude00",
  "permissions": {"allow": ["Bash(ls)"], "n": 3, "t": true, "z": null},
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "python runtime/dispatch/hooks.py"}]},
      {"hooks": [{"type": "command", "command": "other-tool"}], "matcher": "*"},
      {"dream_studio_managed": true, "hooks": [{"command": "something"}]}
    ],
    "Stop": [{"hooks": [{"command": "python -m runtime.dispatch.hooks"}]}],
    "PreToolUse": [{"hooks": [{"command": "keep me"}]}],
    "Empty": []
  },
  "last": [1, 2, {"a": []}]
}"#,
        ),
        step(),
    ));
    // What release #879 wrote for four events, with no `dream_studio_managed` flag: the module it
    // runs is deleted, so `ds doctor --fix` must retire these groups and keep the neighbours.
    s.push((
        "retire_removes_the_deleted_emitter_groups_and_keeps_the_rest",
        settings(
            r#"{
  "model": "keep",
  "hooks": {
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "C:\\app\\python.exe -I -X utf8 -m emitters.claude_code.run UserPromptSubmit"}]},
      {"hooks": [{"type": "command", "command": "other-tool"}]}
    ],
    "PostToolUse": [{"hooks": [{"command": "python -I -X utf8 -m emitters.claude_code.run PostToolUse"}]}],
    "PostCompact": [{"hooks": [{"command": "python -I -X utf8 -m emitters.claude_code.run PostCompact"}]}],
    "Stop": [
      {"hooks": [{"command": "python /x/emitters/claude_code/run.py Stop"}]},
      {"hooks": [{"command": "python -m emitters.claude_code.other"}]}
    ]
  }
}"#,
        ),
        step(),
    ));
    // A user's hook that only mentions a Studio module or script is kept, group and all.
    s.push((
        "retire_a_user_hook_that_mentions_a_studio_module_is_kept",
        settings(
            r#"{"hooks": {"UserPromptSubmit": [
  {"hooks": [{"command": "echo 'see -m emitters.claude_code.run docs'"}]},
  {"hooks": [{"command": "python -m emitters.claude_code.runner"}]},
  {"hooks": [{"command": "python -m emitters.claude_code.run_all"}]},
  {"hooks": [{"command": "python -m emitters.claude_code.run.sub"}]},
  {"hooks": [{"command": "python -m emitters.claude_code.other"}]},
  {"hooks": [{"command": "python /srv/myemitters/claude_code/run.py"}]},
  {"hooks": [{"command": "echo -m runtime.dispatch.hooks"}]}
]}}"#,
        ),
        step(),
    ));
    // One group holding a Studio hook and a user's: only the Studio hooks go.
    s.push((
        "retire_a_mixed_group_loses_only_the_studio_hooks",
        settings(
            r#"{"model": "keep", "hooks": {
  "Stop": [
    {"matcher": "*", "hooks": [
      {"type": "command", "command": "python -I -X utf8 -m emitters.claude_code.run Stop"},
      {"type": "command", "command": "python -m emitters.claude_code.runner"},
      {"type": "command", "command": "python /x/emitters/claude_code/run.py Stop"}
    ]},
    {"hooks": [{"command": "python -m runtime.dispatch.hooks"}, {"command": "python @ROOT@/c/hooks/run.py"}]},
    {"hooks": [{"command": "other-tool"}]}
  ]
}}"#,
        ),
        step(),
    ));
    // Every shape the old installers wrote, retired; the neighbour kept.
    let group = |command: &str| json!({"hooks": [{"command": command}]});
    s.push((
        "retire_every_old_studio_shape",
        settings(
            &json!({"hooks": {"Stop": [
                group("\"C:\\Python312\\python.exe\" \"@ROOT@/c/hooks/run.py\" Stop"),
                group("python @ROOT@/c/hooks/dispatch/hooks.py UserPromptSubmit"),
                group("python C:\\x\\emitters\\claude_code\\run.py Stop"),
                group("python C:\\X\\Emitters\\Claude_Code\\Run.py Stop"),
                group(&one_liner("emitter", "'emitters'/'claude_code'/'run.py'", ",'Stop'")),
                group(&one_liner("script", "'runtime'/'hooks'/'enqueue.py'", ",'PostToolUse'")),
                group("/opt/ds/venv/bin/python -I -X utf8 -m runtime.hooks.meta.on-edit-enforce"),
                group("/opt/ds/venv/bin/python -I -X utf8 -m runtime.hooks.meta.on-stop-enforce"),
                group("\"D:/repo/runtime/hooks/enqueue-native/target/release/ds-enqueue.exe\" PostToolUse"),
                group("/x/runtime/hooks/enforce-native/target/release/ds-enforce"),
                group("other-tool")
            ]}})
            .to_string(),
        ),
        step(),
    ));
    // A comment never opens a quote and a bare carriage return ends a command: Studio's hooks with
    // a trailing comment or CR go, and the user's command that follows one is kept.
    s.push((
        "retire_comments_and_carriage_returns",
        settings(
            &json!({"hooks": {"Stop": [
                group("python -m runtime.dispatch.hooks Stop # it's retired"),
                group("python -m emitters.claude_code.run Stop\r"),
                group("python -m runtime.dispatch.hooks Stop # don't\nnotify-send mine\n# it's done"),
                group("python -m runtime.dispatch.hooks Stop\rnotify-send mine"),
                group("python /x/emitters/claude_code/run.py/ Stop"),
                group("/x/runtime/hooks/enqueue-native/target/release/ds-enqueue/ PostToolUse"),
                group("other-tool")
            ]}})
            .to_string(),
        ),
        step(),
    ));
    // What is kept although it mentions or starts like a Studio hook: a user's own script named
    // hooks/run.py, a Studio command chained to a user's, a one-liner that only contains the text.
    s.push((
        "retire_user_scripts_and_chains_are_kept",
        settings(
            &json!({"hooks": {"Stop": [
                group("python /home/runner/myproject/hooks/run.py Stop"),
                group("python ~/myproject/hooks/run.py Stop"),
                group("python3 /srv/app/.git/hooks/run.py"),
                group("python -m emitters.claude_code.run Stop && ~/bin/mine.sh"),
                group("~/bin/mine.sh ; python -m emitters.claude_code.run Stop"),
                group("python -m runtime.dispatch.hooks Stop > ~/stop.log"),
                group("python -m runtime.dispatch.hooks Stop | tee ~/stop.log"),
                group("python -c \"import runpy; runpy.run_path('mine.py') # 'dispatch'/'hooks.py'\""),
                group("python -m runtime.dispatch.hooks \\\" ; ~/bin/mine.sh \\\""),
                group("python -m runtime.dispatch.hooks \"$(~/bin/mine.sh)\""),
                group("python -m runtime.dispatch.hooks \"Stop ; ~/bin/mine.sh"),
                group("/usr/local/bin/ds-enqueue PostToolUse")
            ]}})
            .to_string(),
        ),
        step(),
    ));
    // The flag no longer makes a hook Studio's: a flagged group keeps a hook of the user's and
    // loses only the Studio hook beside it; one with nothing in it goes.
    s.push((
        "retire_a_flagged_group_keeps_the_users_hooks",
        settings(
            r#"{"hooks": {"Stop": [
  {"dream_studio_managed": true, "hooks": [{"command": "~/bin/mine.sh"}]},
  {"dream_studio_managed": true, "hooks": [{"command": "python -m runtime.dispatch.hooks Stop"}, {"command": "~/bin/mine.sh"}]},
  {"dream_studio_managed": true, "hooks": []},
  {"dream_studio_managed": true}
]}}"#,
        ),
        step(),
    ));
    // The compiled hooks of the old installer go, flagged or not, by their exact path; a
    // `ds-enqueue` of the user's own stays.
    s.push((
        "retire_native_commands_in_a_managed_group",
        settings(
            r#"{"hooks": {"PostToolUse": [
  {"dream_studio_managed": true, "hooks": [{"command": "\"D:/repo/runtime/hooks/enqueue-native/target/release/ds-enqueue.exe\" PostToolUse"}]},
  {"dream_studio_managed": true, "hooks": [{"command": "/x/runtime/hooks/enforce-native/target/release/ds-enforce"}]},
  {"dream_studio_managed": true, "hooks": [{"command": "/usr/local/bin/ds-enqueue PostToolUse"}]},
  {"hooks": [{"command": "/opt/mine/target/release/ds-enforce"}]}
]}}"#,
        ),
        step(),
    ));
    // A group with no hooks in it is not a group of only Studio's hooks.
    s.push((
        "retire_groups_with_no_hooks_are_kept",
        settings(r#"{"hooks": {"Stop": [{"hooks": []}, {}, {"matcher": "*", "hooks": []}]}}"#),
        step(),
    ));
    // A command that is a list or an object is no text a shell could run, so it is nobody's
    // Studio hook; the group beside it is retired and the file is written.
    s.push((
        "retire_commands_that_are_lists_or_objects_match_nothing",
        settings(
            r#"{"hooks": {"E": [
  {"hooks": [{"command": ["python", "-m", "runtime.dispatch.hooks"]}, {"command": {"a": 1}}]},
  {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}
]}}"#,
        ),
        step(),
    ));
    s.push((
        "retire_nothing_to_remove_leaves_the_file_alone",
        settings(r#"{ "hooks": {"Stop": [{"hooks": [{"command": "keep"}]}]},   "n": 1.5 }"#),
        step(),
    ));
    s.push((
        "retire_no_settings",
        json!({"files": {}, "dirs": ["c"]}),
        step(),
    ));
    s.push(("retire_no_hooks_key", settings(r#"{"a": 1}"#), step()));
    s.push((
        "retire_hooks_is_a_list",
        settings(r#"{"hooks": []}"#),
        step(),
    ));
    s.push((
        "retire_hooks_is_null",
        settings(r#"{"hooks": null}"#),
        step(),
    ));
    s.push((
        "retire_an_event_that_is_an_empty_string_becomes_a_list",
        settings(r#"{"hooks": {"A": "", "B": {}, "C": [{"dream_studio_managed": 1}]}}"#),
        step(),
    ));
    for (name, managed) in [
        ("true", "true"),
        ("one", "1"),
        ("text", "\"x\""),
        ("list", "[0]"),
        ("object", "{\"a\": 1}"),
        ("false", "false"),
        ("zero", "0"),
        ("empty_text", "\"\""),
        ("empty_list", "[]"),
        ("empty_object", "{}"),
        ("null", "null"),
    ] {
        s.push((
            Box::leak(format!("retire_managed_{name}").into_boxed_str()),
            settings(&format!(
                r#"{{"hooks": {{"E": [{{"dream_studio_managed": {managed}}}, {{"hooks": [{{"command": "python runtime/dispatch/hooks.py"}}]}}]}}}}"#
            )),
            step(),
        ));
    }
    s.push((
        "retire_commands_that_are_null_bool_or_numbers_match_nothing",
        settings(
            r#"{"hooks": {"E": [{"hooks": [{"command": null}, {"command": true}, {"command": 7}, {}]}, {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#,
        ),
        step(),
    ));
    s.push((
        "retire_a_group_without_hooks_or_with_empty_ones",
        settings(
            r#"{"hooks": {"E": [{}, {"hooks": ""}, {"hooks": {}}, {"hooks": []}, {"hooks": [{"command": "python runtime/dispatch/hooks.py"}]}]}}"#,
        ),
        step(),
    ));
    s.push((
        "retire_duplicate_keys_keep_the_first_position",
        settings(r#"{"a": 1, "hooks": {"E": [{"dream_studio_managed": true}]}, "b": 2, "a": 3}"#),
        step(),
    ));
    s.push((
        "retire_large_integers",
        settings(
            r#"{"big": 18446744073709551615, "neg": -9223372036854775808, "hooks": {"E": [{"dream_studio_managed": true}]}}"#,
        ),
        step(),
    ));
    for (name, body) in [
        ("top_level_list", "[]"),
        ("top_level_null", "null"),
        ("not_json", "{nope"),
        ("empty_file", ""),
        ("event_is_null", r#"{"hooks": {"E": null}}"#),
        ("event_is_a_string", r#"{"hooks": {"E": "abc"}}"#),
        ("event_is_an_object", r#"{"hooks": {"E": {"a": 1}}}"#),
        ("group_is_a_string", r#"{"hooks": {"E": ["x"]}}"#),
        ("group_is_null", r#"{"hooks": {"E": [null]}}"#),
        (
            "group_hooks_is_a_string",
            r#"{"hooks": {"E": [{"hooks": "abc"}]}}"#,
        ),
        (
            "group_hooks_is_null",
            r#"{"hooks": {"E": [{"hooks": null}]}}"#,
        ),
        (
            "hook_is_a_string",
            r#"{"hooks": {"E": [{"hooks": ["x"]}]}}"#,
        ),
        (
            "failure_after_a_removable_group",
            r#"{"hooks": {"A": [{"dream_studio_managed": true}], "B": ["x"]}}"#,
        ),
    ] {
        s.push((
            Box::leak(format!("retire_python_raises_{name}").into_boxed_str()),
            settings(body),
            step(),
        ));
    }
    // Python writes these, the port must not: floats print as Python repr.
    for (name, body) in [
        (
            "a_float",
            r#"{"f": 1.5, "hooks": {"E": [{"dream_studio_managed": true}]}}"#,
        ),
        (
            "an_exponent",
            r#"{"f": 1e3, "hooks": {"E": [{"dream_studio_managed": true}]}}"#,
        ),
        (
            "a_huge_integer",
            r#"{"f": 123456789012345678901234567890, "hooks": {"E": [{"dream_studio_managed": true}]}}"#,
        ),
        (
            "nan",
            r#"{"f": NaN, "hooks": {"E": [{"dream_studio_managed": true}]}}"#,
        ),
    ] {
        s.push((
            Box::leak(format!("retire_python_writes_{name}").into_boxed_str()),
            settings(body),
            vec![declines(retire("@/c"))],
        ));
    }
    s.push((
        "retire_settings_that_is_not_utf8",
        json!({"files": {"c/settings.json": {"hex": "7b22ff227d"}}, "dirs": []}),
        step(),
    ));
}

fn failed_and_stale_scenarios(s: &mut Vec<Scenario>) {
    s.push((
        "failed_no_directory",
        json!({"files": {}, "dirs": ["h"]}),
        vec![json!({"fn": "failed", "home": "@/h"})],
    ));
    s.push((
        "failed_a_home_that_does_not_exist",
        json!({"files": {}, "dirs": []}),
        vec![json!({"fn": "failed", "home": "@/nowhere"})],
    ));
    s.push((
        "failed_counts_json_files_by_python_suffix",
        json!({"files": {
            "h/events/failed/a.json": "{}",
            "h/events/failed/b.json": "{}",
            "h/events/failed/.json": "{}",
            "h/events/failed/c.JSON": "{}",
            "h/events/failed/d.json.bak": "{}",
            "h/events/failed/e.tar.json": "{}",
            "h/events/failed/f.": "{}",
            "h/events/failed/..json": "{}",
            "h/events/failed/g.txt": "{}",
            "h/events/failed/xjson": "{}",
            "h/events/failed/y_json": "{}",
            "h/events/failed/noext": "{}",
            "h/events/failed/sub/h.json": "{}",
            "h/events/failed/caf\u{e9}.json": "{}"
        }, "dirs": ["h/events/failed/dir.json"]}),
        vec![json!({"fn": "failed", "home": "@/h"})],
    ));
    s.push((
        "failed_the_directory_is_a_file",
        json!({"files": {"h/events/failed": "x"}, "dirs": []}),
        vec![json!({"fn": "failed", "home": "@/h"})],
    ));
    s.push((
        "stale_a_clean_home",
        json!({"files": {
            "h/state/studio.db": "x",
            "h/state/deep/er/files.db": "x",
            "h/diagnostics/d.db": "x",
            "h/backups/b1/studio.db": "x",
            "h/other.txt": "x"
        }, "dirs": []}),
        vec![json!({"fn": "stale", "home": "@/h"})],
    ));
    s.push((
        "stale_databases_anywhere_else",
        json!({"files": {
            "h/state/studio.db": "x",
            "h/ghost.db": "x",
            "h/events/spool/odd.db": "x",
            "h/state2/studio.db": "x",
            "h/app/venv/lib/cache.db": "x",
            "h/.hidden.db": "x",
            "h/.db": "x",
            "h/notdb": "x",
            "h/db": "x",
            "h/x.db.bak": "x",
            "h/caf\u{e9}.db": "x"
        }, "dirs": ["h/dir.db/inner", "h/state/nested.db"]}),
        vec![json!({"fn": "stale", "home": "@/h"})],
    ));
    s.push((
        "stale_a_home_that_does_not_exist",
        json!({"files": {}, "dirs": []}),
        vec![json!({"fn": "stale", "home": "@/nowhere"})],
    ));
    s.push((
        "stale_the_home_is_a_file",
        json!({"files": {"h": "x"}, "dirs": []}),
        vec![json!({"fn": "stale", "home": "@/h"})],
    ));
}

fn version_scenarios(s: &mut Vec<Scenario>) {
    let v = |source: &str| json!({"fn": "version", "source": source, "home": "@/h"});
    let tree = |version: Option<&str>, marker: Option<&str>| {
        let mut files = serde_json::Map::new();
        if let Some(x) = version {
            files.insert("src/VERSION".into(), json!(x));
        }
        if let Some(m) = marker {
            files.insert("h/state/installed-version".into(), json!(m));
        }
        json!({"files": files, "dirs": ["h", "src"]})
    };
    s.push((
        "version_no_version_file",
        tree(None, Some("155 abc")),
        vec![v("@/src")],
    ));
    s.push((
        "version_nothing_installed",
        tree(Some("155\n"), None),
        vec![v("@/src")],
    ));
    s.push((
        "version_different",
        tree(Some("155\n"), Some("154 abc")),
        vec![v("@/src")],
    ));
    s.push((
        "version_equal_bare_marker",
        tree(Some("155\n"), Some("155")),
        vec![v("@/src")],
    ));
    s.push((
        "version_equal_and_a_commit_but_no_code_commit",
        tree(Some("155"), Some("155 0123456789abcdef")),
        vec![v("@/src")],
    ));
    s.push((
        "version_unicode_space_around_the_version",
        tree(Some("\u{a0}155\u{2003}"), Some("155")),
        vec![v("@/src")],
    ));
    let app = |sha: &str| {
        json!({"files": {
            "src/VERSION": "155",
            "h/state/installed-version": "155 0123456789abcdef0123",
            "h/app/x/app.json": sha,
            "h/app/x/venv/lib/site/VERSION": "155"
        }, "dirs": []})
    };
    s.push((
        "version_same_commit_in_app_json",
        app(r#"{"sha": "0123456789abcdef0123", "version": "155"}"#),
        vec![v("@/h/app/x/venv/lib/site")],
    ));
    s.push((
        "version_other_commit_in_app_json",
        app(r#"{"sha": "fedcba98765432109876"}"#),
        vec![v("@/h/app/x/venv/lib/site")],
    ));
    s.push((
        "version_app_json_without_a_sha",
        app(r#"{"version": "155"}"#),
        vec![v("@/h/app/x/venv/lib/site")],
    ));
    s.push((
        "version_app_json_with_an_empty_sha",
        app(r#"{"sha": ""}"#),
        vec![v("@/h/app/x/venv/lib/site")],
    ));
    s.push((
        "version_app_json_with_a_sha_that_is_a_number",
        app(r#"{"sha": 5}"#),
        vec![v("@/h/app/x/venv/lib/site")],
    ));
    s.push((
        "version_app_json_that_is_a_list_raises",
        app("[]"),
        vec![v("@/h/app/x/venv/lib/site")],
    ));
    s.push((
        "version_app_json_that_is_not_json_raises",
        app("{nope"),
        vec![v("@/h/app/x/venv/lib/site")],
    ));
    s.push((
        "version_an_app_json_in_the_code_root_itself_is_not_looked_at",
        json!({"files": {
            "src/VERSION": "155",
            "h/state/installed-version": "155 0123456789abcdef0123",
            "src/app.json": r#"{"sha": "0123456789abcdef0123"}"#
        }, "dirs": []}),
        vec![v("@/src")],
    ));
    s.push((
        "version_neither_a_version_file_nor_an_installed_one",
        json!({"files": {}, "dirs": ["h", "src"]}),
        vec![v("@/src")],
    ));
    s.push((
        "version_a_checkout_asks_git",
        json!({"files": {"src/VERSION": "155", "h/state/installed-version": "155 abc"}, "dirs": ["src/.git"]}),
        vec![declines(v("@/src"))],
    ));
    s.push((
        "version_file_that_is_not_utf8_raises",
        json!({"files": {"src/VERSION": {"hex": "ff3135"}, "h/state/installed-version": "155"}, "dirs": []}),
        vec![v("@/src")],
    ));
    s.push((
        "version_file_with_a_control_separator",
        json!({"files": {"src/VERSION": "155\u{1d}", "h/state/installed-version": "155"}, "dirs": []}),
        vec![declines(v("@/src"))],
    ));
}

fn scenarios() -> Vec<Scenario> {
    let mut s = vec![];
    dispatcher_scenarios(&mut s);
    retire_scenarios(&mut s);
    failed_and_stale_scenarios(&mut s);
    version_scenarios(&mut s);
    s
}

fn settings_text(root: &Path) -> Value {
    fs::read(root.join("c/settings.json"))
        .map(|b| json!(String::from_utf8_lossy(&b).replace("\r\n", "\n")))
        .unwrap_or(Value::Null)
}

/// Paths as the reference writes them: relative to the root, with forward slashes.
fn tidy(value: &mut Value, root: &Path) {
    match value {
        Value::String(text) => {
            *text = text
                .replace(&root.display().to_string(), "<ROOT>")
                .replace('\\', "/");
        }
        Value::Array(items) => items.iter_mut().for_each(|i| tidy(i, root)),
        Value::Object(map) => map.values_mut().for_each(|v| tidy(v, root)),
        _ => {}
    }
}

fn run_step(root: &Path, step: &Value) -> Result<Value, Declined> {
    let path = |key: &str| at(root, step[key].as_str().unwrap());
    match step["fn"].as_str().unwrap() {
        "dispatcher" => dispatcher_hooks_present(&path("claude")).map(|b| json!(b)),
        "retire" => retire_studio_hooks(&path("claude")).map(|n| json!(n)),
        "failed" => Ok(failed_events(&path("home"))),
        "stale" => stale_dbs(&path("home")).map(|mut v| {
            let list = v["stale_dbs"].as_array_mut().unwrap();
            list.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
            v
        }),
        _ => version_current(&path("source"), &path("home")),
    }
}

#[test]
fn every_scenario_matches_the_python_reference() {
    for (name, tree, steps) in scenarios() {
        let inputs = json!({"tree": tree, "steps": steps});
        let want = golden(
            env!("CARGO_MANIFEST_DIR"),
            &format!("doctor_{name}"),
            &inputs,
            |py| {
                let dir = tempfile::tempdir().unwrap();
                let root = root_of(&dir);
                build(&root, &tree);
                let out = py.run(
                    REFERENCE,
                    &[
                        root.to_str().unwrap(),
                        &serde_json::to_string(&steps).unwrap(),
                    ],
                );
                serde_json::from_str(&out).expect("the reference prints JSON")
            },
        );
        let want = want.as_array().unwrap();
        assert_eq!(want.len(), steps.len(), "{name}: one answer per step");

        let dir = tempfile::tempdir().unwrap();
        let root = root_of(&dir);
        build(&root, &tree);
        for (i, wanted) in want.iter().enumerate() {
            let step = &steps[i];
            let before = settings_text(&root);
            let got = run_step(&root, step);
            let is_retire = step["fn"] == "retire";
            if wanted.get("raised").is_some() || step.get("declines").is_some() {
                assert!(got.is_err(), "{name} step {i}: the port answered {got:?}");
                assert_eq!(
                    settings_text(&root),
                    before,
                    "{name} step {i}: wrote before declining"
                );
                continue;
            }
            let mut got = got.unwrap_or_else(|e| panic!("{name} step {i}: declined {e:?}"));
            tidy(&mut got, &root);
            assert_eq!(got, wanted["value"], "{name} step {i}: value");
            if is_retire {
                assert_eq!(
                    settings_text(&root),
                    wanted["settings"],
                    "{name} step {i}: the settings file afterwards"
                );
                if got.as_u64() > Some(0) {
                    // A text-mode write: CRLF on Windows only.
                    let bytes = fs::read(root.join("c/settings.json")).unwrap();
                    assert_eq!(
                        bytes.windows(2).any(|w| w == b"\r\n"),
                        cfg!(windows),
                        "{name} step {i}: line ends"
                    );
                }
            }
        }
    }
}
