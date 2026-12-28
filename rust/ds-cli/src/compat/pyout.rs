//! What Python's `print(json.dumps(doc, indent=2, sort_keys=True))` writes, for a document
//! built from [`PyJson`] values, and the locations Python resolves for a `ds` invocation.
//!
//! Output text must be what a Python text-mode `print` leaves on stdout: every `\n` becomes
//! `\r\n` on Windows. [`text`] does that to a whole block, so a multi-line document is
//! translated line by line exactly as Python's stream does.

use std::path::{Path, PathBuf};

use ds_authority::pyjson::{dumps_str, PyJson};
use ds_authority::pytext::repr_float;

use super::Env;

/// The platform's newline, as Python's text-mode `print` ends a line.
pub const NEWLINE: &str = if cfg!(windows) { "\r\n" } else { "\n" };

/// `print(text)`: `text` and a newline, each `\n` written as the platform's line ending.
pub fn text(block: &str) -> String {
    format!("{block}\n").replace('\n', NEWLINE)
}

/// `json.dumps(value, indent=2, sort_keys=True)` (ensure_ascii on, default separators).
pub fn dumps(value: &PyJson) -> String {
    let mut out = String::new();
    write_value(&mut out, value, 0);
    out
}

/// `print(json.dumps(value, indent=2, sort_keys=True))`.
pub fn print_json(value: &PyJson) -> String {
    text(&dumps(value))
}

fn write_value(out: &mut String, value: &PyJson, depth: usize) {
    match value {
        PyJson::Null => out.push_str("null"),
        PyJson::Bool(true) => out.push_str("true"),
        PyJson::Bool(false) => out.push_str("false"),
        PyJson::Int(_) => out.push_str(&value.py_repr()),
        PyJson::Float(f) => out.push_str(&float(*f)),
        PyJson::Str(s) => out.push_str(&dumps_str(s)),
        PyJson::List(items) if items.is_empty() => out.push_str("[]"),
        PyJson::List(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                out.push_str(if i == 0 { "\n" } else { ",\n" });
                indent(out, depth + 1);
                write_value(out, item, depth + 1);
            }
            out.push('\n');
            indent(out, depth);
            out.push(']');
        }
        PyJson::Dict(items) if items.is_empty() => out.push_str("{}"),
        PyJson::Dict(items) => {
            let mut sorted: Vec<&(String, PyJson)> = items.iter().collect();
            // Python sorts str keys by code point, which is UTF-8 byte order.
            sorted.sort_by(|a, b| a.0.cmp(&b.0));
            out.push('{');
            for (i, (key, item)) in sorted.into_iter().enumerate() {
                out.push_str(if i == 0 { "\n" } else { ",\n" });
                indent(out, depth + 1);
                out.push_str(&dumps_str(key));
                out.push_str(": ");
                write_value(out, item, depth + 1);
            }
            out.push('\n');
            indent(out, depth);
            out.push('}');
        }
    }
}

fn indent(out: &mut String, depth: usize) {
    for _ in 0..depth {
        out.push_str("  ");
    }
}

/// `json.dumps` of a float: `float.__repr__`, except the three non-finite values.
fn float(f: f64) -> String {
    if f.is_nan() {
        "NaN".into()
    } else if f.is_infinite() {
        if f > 0.0 { "Infinity" } else { "-Infinity" }.into()
    } else {
        repr_float(f)
    }
}

pub fn s(value: &str) -> PyJson {
    PyJson::Str(value.to_string())
}

pub fn int(value: i64) -> PyJson {
    PyJson::Int(value.to_string())
}

pub fn dict(items: Vec<(&str, PyJson)>) -> PyJson {
    PyJson::Dict(items.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

pub fn list_of_str(items: &[&str]) -> PyJson {
    PyJson::List(items.iter().map(|i| s(i)).collect())
}

/// An environment variable as Python's `if os.environ.get(name):` sees it: empty is unset.
pub fn var(env: &Env, name: &str) -> Option<String> {
    (env.var)(name).filter(|v| !v.is_empty())
}

pub fn absolute(path: &str, cwd: &Path) -> PathBuf {
    let p = Path::new(path);
    if p.is_absolute() {
        p.to_path_buf()
    } else {
        cwd.join(p)
    }
}

/// Where Python's `ds` finds the Dream Studio home and the authority file.
///
/// `--home` sets `DREAM_STUDIO_HOME` and `DREAM_STUDIO_DB_PATH` for the whole run
/// (`_home_environment`), and wins over the environment. Without it the home is
/// `DREAM_STUDIO_HOME`, and the authority is `DREAM_STUDIO_DB_PATH` when that is set and
/// `<home>/state/studio.db` when not. `None` when only Python can say: no home named (an
/// installed app defaults to the home recorded in its own venv), an empty `--home`
/// (`Path(args.home) if args.home else None`) or a `~` Python expands.
pub struct Where {
    pub home: PathBuf,
    pub db: PathBuf,
}

pub fn locate(home: Option<&str>, env: &Env) -> Option<Where> {
    if let Some(h) = home {
        if h.is_empty() {
            return None;
        }
        let home = absolute(h, &env.cwd);
        let db = home.join("state").join("studio.db");
        return Some(Where { home, db });
    }
    let named = var(env, "DREAM_STUDIO_HOME")?;
    if named.starts_with('~') {
        return None;
    }
    let home = absolute(&named, &env.cwd);
    let db = match var(env, "DREAM_STUDIO_DB_PATH") {
        Some(p) => absolute(&p, &env.cwd),
        None => home.join("state").join("studio.db"),
    };
    Some(Where { home, db })
}

/// `Path(DREAM_STUDIO_DB_PATH)` or, with `--home`, `<home>/state/studio.db`, for a command that
/// needs the authority file but not the home (`core.config.database._default_db_path`).
/// Without `--home` and without the variable the answer is the home's, which needs one.
pub fn locate_db(home: Option<&str>, env: &Env) -> Option<PathBuf> {
    if home.is_none() {
        if let Some(p) = var(env, "DREAM_STUDIO_DB_PATH") {
            // `Path(override)` is not expanded: a `~` is an ordinary relative name.
            return Some(absolute(&p, &env.cwd));
        }
    }
    locate(home, env).map(|w| w.db)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env_with<'a>(
        vars: &'a std::collections::HashMap<&'static str, String>,
        var: &'a dyn Fn(&str) -> Option<String>,
    ) -> Env<'a> {
        let _ = vars;
        Env {
            var,
            cwd: PathBuf::from("/w"),
        }
    }

    fn at(home: Option<&str>, vars: &[(&'static str, &str)]) -> Option<(PathBuf, PathBuf)> {
        let map: std::collections::HashMap<_, _> =
            vars.iter().map(|(k, v)| (*k, v.to_string())).collect();
        let var = |name: &str| map.get(name).cloned();
        let env = env_with(&map, &var);
        locate(home, &env).map(|w| (w.home, w.db))
    }

    fn db_at(home: Option<&str>, vars: &[(&'static str, &str)]) -> Option<PathBuf> {
        let map: std::collections::HashMap<_, _> =
            vars.iter().map(|(k, v)| (*k, v.to_string())).collect();
        let var = |name: &str| map.get(name).cloned();
        let env = env_with(&map, &var);
        locate_db(home, &env)
    }

    #[test]
    fn dumps_is_what_python_prints_for_indent_2_and_sorted_keys() {
        let doc = PyJson::Dict(vec![
            ("b".into(), PyJson::List(vec![])),
            ("a".into(), PyJson::Dict(vec![])),
            (
                "\u{e9}".into(),
                PyJson::List(vec![int(1), PyJson::Float(1.5), PyJson::Null, s("x\"\n")]),
            ),
            ("c".into(), PyJson::Bool(true)),
            ("Z".into(), PyJson::Float(f64::NAN)),
            ("Y".into(), PyJson::Float(f64::NEG_INFINITY)),
            ("X".into(), PyJson::Float(1e16)),
            ("W".into(), PyJson::Int("-0".into())),
        ]);
        assert_eq!(
            dumps(&doc),
            "{\n  \"W\": 0,\n  \"X\": 1e+16,\n  \"Y\": -Infinity,\n  \"Z\": NaN,\n  \"a\": {},\n  \
             \"b\": [],\n  \"c\": true,\n  \"\\u00e9\": [\n    1,\n    1.5,\n    null,\n    \
             \"x\\\"\\n\"\n  ]\n}"
        );
    }

    #[test]
    fn print_ends_the_block_with_the_platform_newline_on_every_line() {
        let out = print_json(&dict(vec![("a", int(1))]));
        assert_eq!(out, format!("{{{NEWLINE}  \"a\": 1{NEWLINE}}}{NEWLINE}"));
        assert_eq!(text("x"), format!("x{NEWLINE}"));
    }

    #[test]
    fn home_flag_names_the_home_and_the_authority_and_beats_the_environment() {
        let got = at(
            Some("/h"),
            &[
                ("DREAM_STUDIO_HOME", "/e"),
                ("DREAM_STUDIO_DB_PATH", "/e/x.db"),
            ],
        )
        .unwrap();
        assert_eq!(
            got,
            (PathBuf::from("/h"), PathBuf::from("/h/state/studio.db"))
        );
        let (home, _) = at(Some("rel"), &[]).unwrap();
        assert_eq!(home, Path::new("/w/rel"));
        assert_eq!(at(Some(""), &[("DREAM_STUDIO_HOME", "/e")]), None);
    }

    #[test]
    fn without_a_flag_the_variables_decide_and_nothing_else_does() {
        let got = at(None, &[("DREAM_STUDIO_HOME", "/e")]).unwrap();
        assert_eq!(
            got,
            (PathBuf::from("/e"), PathBuf::from("/e/state/studio.db"))
        );
        let got = at(
            None,
            &[
                ("DREAM_STUDIO_HOME", "/e"),
                ("DREAM_STUDIO_DB_PATH", "/d/x.db"),
            ],
        )
        .unwrap();
        assert_eq!(got, (PathBuf::from("/e"), PathBuf::from("/d/x.db")));
        // No home named, an empty one, one Python expands: only Python can say.
        assert_eq!(at(None, &[]), None);
        assert_eq!(at(None, &[("DREAM_STUDIO_DB_PATH", "/d/x.db")]), None);
        assert_eq!(at(None, &[("DREAM_STUDIO_HOME", "")]), None);
        assert_eq!(at(None, &[("DREAM_STUDIO_HOME", "~/x")]), None);
    }

    #[test]
    fn the_authority_alone_needs_no_home_when_its_variable_names_it() {
        assert_eq!(
            db_at(None, &[("DREAM_STUDIO_DB_PATH", "/d/x.db")]),
            Some(PathBuf::from("/d/x.db"))
        );
        assert_eq!(
            db_at(None, &[("DREAM_STUDIO_DB_PATH", "rel.db")]),
            Some(PathBuf::from("/w/rel.db"))
        );
        // `--home` wins over the variable.
        assert_eq!(
            db_at(Some("/h"), &[("DREAM_STUDIO_DB_PATH", "/d/x.db")]),
            Some(PathBuf::from("/h/state/studio.db"))
        );
        assert_eq!(db_at(None, &[]), None);
    }
}
