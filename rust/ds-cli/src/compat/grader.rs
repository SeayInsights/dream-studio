//! `ds grader profiles` with no `--grader-profile`: which provider grades each role,
//! `interfaces/cli/commands/grader.py` over `config/grader_profiles.py` (`describe_grader_selection`).
//!
//! Pure: the environment, an optional JSON config file and the built-in default profile. The
//! precedence is Python's: `DS_GRADER_STUB`, a per-role `DS_GRADER_PROFILE_<ROLE>`, the config
//! file's role entry then its `default`, the built-in `default`.
//!
//! Declined where Python's answer is not reproducible: `DS_GRADER_STUB` (the profile names
//! `sys.executable`, Python's own path), an env value `shlex.split` rejects (a traceback), a
//! config file that is not UTF-8 or JSON that `json.loads` takes and this cannot hold, and a
//! config entry that is not an object.

use ds_authority::pyjson::{loads, LoadError, PyJson};

use super::pyout::{dict, list_of_str, print_json, s, var};
use super::{Env, Outcome};

const ROLES: [&str; 5] = [
    "completion",
    "correctness",
    "quality",
    "migration",
    "falsification",
];

pub fn run(env: &Env) -> Option<Outcome> {
    if var(env, "DS_GRADER_STUB").is_some() {
        return None;
    }
    let config = load_config(env)?;
    let mut mapping = Vec::new();
    for role in ROLES {
        let (provider_id, command, model_id) = resolve(role, env, &config)?;
        mapping.push((
            role,
            dict(vec![
                ("provider_id", provider_id),
                ("command", command),
                ("model_id", model_id),
            ]),
        ));
    }
    let doc = dict(vec![
        ("ok", PyJson::Bool(true)),
        ("grader_selection", dict(mapping)),
        (
            "change_with",
            list_of_str(&[
                "--grader-profile (this command only)",
                "DS_GRADER_PROFILE_<ROLE> (one role)",
                "DS_GRADER_ARGV (all roles)",
                "the config file named by DS_GRADER_PROFILE_CONFIG",
            ]),
        ),
    ]);
    Some(Outcome {
        stdout: print_json(&doc),
        stderr: String::new(),
        code: 0,
    })
}

/// `_load_config_file()`: the file's object, or `{}` for what Python tolerates.
fn load_config(env: &Env) -> Option<PyJson> {
    let empty = PyJson::Dict(Vec::new());
    let Some(path) = var(env, "DS_GRADER_PROFILE_CONFIG") else {
        return Some(empty);
    };
    let path = super::pyout::absolute(&path, &env.cwd);
    let bytes = match std::fs::read(&path) {
        Ok(b) => b,
        // `except OSError`: a missing file, a directory, no permission.
        Err(_) => return Some(empty),
    };
    // A UnicodeDecodeError is not caught by Python: a traceback.
    let body = String::from_utf8(bytes).ok()?;
    match loads(&body) {
        Ok(doc @ PyJson::Dict(_)) => Some(doc),
        Ok(_) => Some(empty),
        Err(LoadError::Decode(_)) => Some(empty),
        Err(LoadError::Unsupported(_)) => None,
    }
}

/// `_normalize(profile)` read for the three keys `describe_grader_selection` reports.
fn normalized(profile: &PyJson) -> Option<(PyJson, PyJson, PyJson)> {
    let PyJson::Dict(_) = profile else {
        return None;
    };
    let command = profile.get("command").cloned().unwrap_or_else(|| {
        profile
            .get("provider_id")
            .cloned()
            .unwrap_or_else(|| s("unknown"))
    });
    let provider_id = profile
        .get("provider_id")
        .cloned()
        .unwrap_or_else(|| command.clone());
    let model_id = profile.get("model_id").cloned().unwrap_or(PyJson::Null);
    Some((provider_id, command, model_id))
}

fn resolve(role: &str, env: &Env, config: &PyJson) -> Option<(PyJson, PyJson, PyJson)> {
    if let Some(argv) = var(env, &format!("DS_GRADER_PROFILE_{}", role.to_uppercase())) {
        let parts = ds_checks::shlex::split(&argv).ok()?;
        let first = parts
            .first()
            .map_or_else(|| "unknown".to_string(), Clone::clone);
        return Some((s(&first), s(&first), PyJson::Null));
    }
    if let Some(entry) = config.get(role) {
        return normalized(entry);
    }
    if let Some(entry) = config.get("default") {
        return normalized(entry);
    }
    Some((s("claude-cli"), s("claude"), PyJson::Null))
}
