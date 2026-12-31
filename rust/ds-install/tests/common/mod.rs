//! Helpers the parity tests share: a canonical temp root, a tree built from JSON, `@`-paths.
//! Each test binary uses some of them.

#![allow(dead_code)]

use std::fs;
use std::path::{Path, PathBuf};

use serde_json::Value;

/// The temp directory as Python's `Path.resolve()` spells it (no `\\?\` prefix on Windows).
pub fn root_of(dir: &tempfile::TempDir) -> PathBuf {
    let canonical = fs::canonicalize(dir.path()).unwrap();
    let text = canonical.to_string_lossy();
    PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(&text).to_string())
}

/// `files`: name -> text (`@ROOT@` in it is the root, with forward slashes), or `{"hex": "..."}`
/// for bytes; `dirs`: directories to make.
pub fn build(root: &Path, tree: &Value) {
    for dir in tree["dirs"].as_array().into_iter().flatten() {
        fs::create_dir_all(root.join(dir.as_str().unwrap())).unwrap();
    }
    for (name, content) in tree["files"].as_object().into_iter().flatten() {
        let path = root.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let bytes = match content.get("hex").and_then(Value::as_str) {
            Some(hex) => (0..hex.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                .collect(),
            None => content
                .as_str()
                .unwrap()
                .replace("@ROOT@", &root.to_string_lossy().replace('\\', "/"))
                .into_bytes(),
        };
        fs::write(path, bytes).unwrap();
    }
}

/// `@/x` is `<root>/x`; anything else is taken as it is.
pub fn at(root: &Path, text: &str) -> PathBuf {
    match text.strip_prefix('@') {
        Some(rest) => PathBuf::from(format!("{}{}", root.display(), rest)),
        None => PathBuf::from(text),
    }
}
