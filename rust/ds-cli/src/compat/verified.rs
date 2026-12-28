//! `ds verified-run capabilities`: the static description of the verified-run interface,
//! `interfaces/cli/commands/verified_run.py::capabilities`.
//!
//! Everything in it is a constant of the Python source except the default isolation backend,
//! which `default_isolation_backend` takes from `os.name` (`wsl` on Windows, `docker` elsewhere)
//! and which fills three fields: `default_provider_isolation`, `default_check_isolation` and
//! `provider_capabilities.claude` (the matrix of that backend). The document is the output
//! Python printed, kept in `verified_capabilities.json`, with those three fields set for this
//! platform; `DS_GOLDEN=check` and the router test fail when Python's answer drifts from it.

use ds_authority::pyjson::{loads, PyJson};

use super::pyout::print_json;
use super::Outcome;

const RECORDED: &str = include_str!("verified_capabilities.json");

fn set(doc: &mut PyJson, path: &[&str], value: PyJson) {
    let PyJson::Dict(items) = doc else {
        panic!("capabilities document is an object")
    };
    let (head, rest) = path.split_first().expect("a path");
    let slot = &mut items
        .iter_mut()
        .find(|(k, _)| k == head)
        .unwrap_or_else(|| panic!("capabilities has no {head}"))
        .1;
    if rest.is_empty() {
        *slot = value;
    } else {
        set(slot, rest, value);
    }
}

/// The envelope `_print_json("capabilities", ...)` prints, for a host whose default
/// isolation backend is `backend`.
pub fn document(backend: &str) -> PyJson {
    let mut doc = loads(RECORDED).expect("verified_capabilities.json is JSON");
    let data = doc.get("data").expect("data").clone();
    let matrix = data
        .get("provider_capabilities")
        .and_then(|p| p.get(&format!("claude_{backend}")))
        .expect("a matrix per backend")
        .clone();
    let name = PyJson::Str(backend.to_string());
    set(
        &mut doc,
        &["data", "default_provider_isolation"],
        name.clone(),
    );
    set(&mut doc, &["data", "default_check_isolation"], name);
    set(
        &mut doc,
        &["data", "provider_capabilities", "claude"],
        matrix,
    );
    doc
}

pub fn capabilities() -> Outcome {
    let backend = if cfg!(windows) { "wsl" } else { "docker" };
    Outcome {
        stderr: String::new(),
        stdout: print_json(&document(backend)),
        code: 0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn data(doc: &PyJson) -> &PyJson {
        doc.get("data").expect("data")
    }

    #[test]
    fn the_host_dependent_fields_follow_the_backend() {
        for backend in ["wsl", "docker"] {
            let doc = document(backend);
            let data = data(&doc);
            let name = PyJson::Str(backend.to_string());
            assert_eq!(data.get("default_provider_isolation"), Some(&name));
            assert_eq!(data.get("default_check_isolation"), Some(&name));
            let caps = data.get("provider_capabilities").expect("matrices");
            assert_eq!(
                caps.get("claude"),
                caps.get(&format!("claude_{backend}")),
                "the default matrix is the backend's"
            );
        }
    }

    #[test]
    fn the_two_backends_differ_only_in_those_fields() {
        let (wsl, docker) = (document("wsl"), document("docker"));
        assert_ne!(wsl, docker);
        let strip = |doc: &PyJson| {
            let mut doc = doc.clone();
            for path in [
                &["data", "default_provider_isolation"][..],
                &["data", "default_check_isolation"],
                &["data", "provider_capabilities", "claude"],
            ] {
                set(&mut doc, path, PyJson::Null);
            }
            doc
        };
        assert_eq!(strip(&wsl), strip(&docker));
    }
}
