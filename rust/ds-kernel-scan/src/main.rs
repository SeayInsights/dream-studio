//! `ds-kernel-scan`: reads a JSON request on stdin, writes the report on stdout.
//!
//! The request is `{"crates": [{"dir": "..", "extra": ["build.rs"], "build_scripts": ["build.rs"],
//! "externs": {"l": "libc"}}]}`: for each crate its directory, the files outside `src/` that are
//! roots of their own, the files that are its build scripts (each is also held to the fixed shapes
//! a listed build script may have), and the dependencies as the source names them with the real
//! crate each stands for. The report has one
//! entry per crate with, for each file, the crates it names, the capabilities it uses, what it
//! refuses and whether it is compiled only into a test build, and `layout`: a sentence for each
//! name under the crate that a file system could open as another file than the one the scan read
//! (`src/MAIN.RS`, `SRC/`, a symbolic link; see `layout.rs`).

use std::collections::HashMap;
use std::io::Read;
use std::path::Path;

use serde_json::{json, Value};

fn strings(request: &Value, key: &str) -> Vec<String> {
    request
        .get(key)
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn crate_report(request: &Value) -> Value {
    let Some(dir) = request.get("dir").and_then(Value::as_str) else {
        return json!({"dir": null, "error": "the request names no `dir`", "files": {}});
    };
    let extra = strings(request, "extra");
    let build_scripts = strings(request, "build_scripts");
    let externs: HashMap<String, String> = request
        .get("externs")
        .and_then(Value::as_object)
        .map(|o| {
            o.iter()
                .filter_map(|(k, v)| v.as_str().map(|v| (k.clone(), v.to_string())))
                .collect()
        })
        .unwrap_or_default();
    match ds_kernel_scan::scan_dir(Path::new(dir), &extra, &build_scripts, externs) {
        Ok(scan) => {
            let files: serde_json::Map<String, Value> = scan
                .files
                .iter()
                .map(|(path, report)| (path.clone(), report.to_json()))
                .collect();
            json!({"dir": dir, "error": null, "files": files, "layout": scan.layout})
        }
        Err(error) => json!({"dir": dir, "error": error.to_string(), "files": {}, "layout": []}),
    }
}

fn main() {
    let mut input = String::new();
    if let Err(error) = std::io::stdin().read_to_string(&mut input) {
        eprintln!("ds-kernel-scan: cannot read the request: {error}");
        std::process::exit(2);
    }
    let request: Value = match serde_json::from_str(&input) {
        Ok(value) => value,
        Err(error) => {
            eprintln!("ds-kernel-scan: the request is not JSON: {error}");
            std::process::exit(2);
        }
    };
    let crates: Vec<Value> = request
        .get("crates")
        .and_then(Value::as_array)
        .map(|list| list.iter().map(crate_report).collect())
        .unwrap_or_default();
    println!("{}", json!({"crates": crates}));
}
