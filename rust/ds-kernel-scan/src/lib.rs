//! The source scan of the kernel dependency check, on a real parser.
//!
//! `core/gates/kernel_dependencies.py` asks, for each file of a kernel crate, which of `std::fs`,
//! `std::net`, `std::process` and `unsafe` it uses, which crates it names, and whether it reaches
//! the system in a way a scan cannot read. A text reading of Rust answered that with a list of
//! spellings, and every round of review found one more spelling. This crate answers it by parsing
//! each file with `syn`, evaluating `cfg` with `test` off, resolving every name through the
//! module tree of the crate and refusing what it cannot read (see `model.rs` for the name
//! resolution, `macros.rs` for the macros it reads, `collect.rs` for the walk).
//!
//! This is a build-time tool. It is not a kernel crate and no kernel crate links it: the dependency
//! check holds its own closure to the policy like any other.

mod build_script;
mod cfg;
mod collect;
mod layout;
mod macros;
mod model;
mod tables;

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::path::Path;

use proc_macro2::TokenStream;
use serde_json::{json, Value};
use syn::visit::Visit;
use syn::Item;

use collect::Collector;
use macros::Grammar;
use model::{Model, Scope, ScopeId};
use tables::{FFI_CRATES, SYSTEM_CRATES};

pub use tables::CAPABILITIES;

pub type FileId = usize;

#[derive(Clone)]
pub enum OccKind {
    /// A path in code or in an attribute.
    Path,
    /// A leaf of a `use` tree.
    Use,
    /// The prefix of a glob import.
    Glob,
    /// A macro call: the tokens between its delimiters.
    Macro(TokenStream),
}

/// A name written in a file, with the scope it stands in. Resolved once every file is walked.
#[derive(Clone)]
pub struct Occ {
    pub file: FileId,
    pub scope: ScopeId,
    pub segs: Vec<String>,
    pub kind: OccKind,
}

/// What the scan found in one file.
#[derive(Default, Debug)]
pub struct FileReport {
    /// The crates the file names, other than `std`, `core` and `alloc`, by real name with `-`
    /// written `_` (a dependency renamed in `Cargo.toml` is reported as the crate it is).
    pub crates: BTreeSet<String>,
    pub capabilities: BTreeSet<&'static str>,
    /// Each a phrase that continues "kernel file <path> ".
    pub refusals: BTreeSet<String>,
    /// The file is declared only under `cfg(test)` (or only inside a file that is), or is a test
    /// file itself: it is compiled only into a test build and is not scanned.
    pub excluded: bool,
}

impl FileReport {
    pub fn to_json(&self) -> Value {
        json!({
            "crates": self.crates,
            "capabilities": self.capabilities,
            "refusals": self.refusals,
            "excluded": self.excluded,
        })
    }
}

#[derive(Default, Clone)]
pub struct Options {
    /// Dependencies as the source names them: `ident -> real crate name` (both with `-` as `_`).
    pub externs: HashMap<String, String>,
    /// Files outside `src/` that are crate roots of their own (a build script).
    pub roots: Vec<String>,
    /// The files that are build scripts of the crate: besides being scanned as code, each is held
    /// to the fixed shapes of `build_script.rs`.
    pub build_scripts: Vec<String>,
}

pub struct State {
    pub model: Model,
    pub files: Vec<String>,
    pub reports: Vec<FileReport>,
    pub occs: Vec<Occ>,
    pub index: HashMap<String, FileId>,
    /// The module scope of each file that has been reached, once for each scope that declares it:
    /// a file two roots declare (`mod common;` in `src/lib.rs` and in `src/main.rs`) or that two
    /// modules declare (the `mod a;` of two `cfg` alternatives) is two modules, each with its own
    /// `super::`, `crate::` and extern prelude. Keyed by the file and the declaring scope (a crate
    /// root, which nothing declares, by its own scope).
    pub file_scope: HashMap<(FileId, ScopeId), ScopeId>,
    /// Module files found and not yet walked: the file, its scope, the directory its own `mod x;`
    /// declarations are looked up in.
    pub pending: Vec<(FileId, ScopeId, String)>,
    /// `#[test]` and `#[bench]` are the compiler's: no import or glob supplies a name `test` or
    /// `bench`. Read as true first; a crate where that is not so is walked again with it false.
    pub test_builtin: bool,
}

fn parent_dir(rel: &str) -> String {
    rel.rsplit_once('/')
        .map(|(dir, _)| dir.to_string())
        .unwrap_or_default()
}

fn is_root_path(rel: &str, options: &Options) -> bool {
    rel == "src/lib.rs"
        || rel == "src/main.rs"
        || options.roots.iter().any(|r| r == rel)
        || rel.strip_prefix("src/bin/").is_some_and(|tail| {
            !tail.contains('/') || tail.ends_with("/main.rs") && tail.matches('/').count() == 1
        })
}

/// The directory a file's own `mod x;` declarations are looked up in: its own directory for a crate
/// root and for `mod.rs`, a directory named like the file for any other.
fn module_dir(rel: &str, root: bool) -> String {
    let parent = parent_dir(rel);
    let name = rel.rsplit('/').next().unwrap_or(rel);
    if root || name == "mod.rs" {
        return parent;
    }
    let stem = name.strip_suffix(".rs").unwrap_or(name);
    if parent.is_empty() {
        stem.to_string()
    } else {
        format!("{parent}/{stem}")
    }
}

/// Every module file a `mod x;` in `items` may mean, whether or not its `cfg` is on.
fn declared(items: &[Item], dir: &str, out: &mut BTreeSet<String>) {
    for item in items {
        let Item::Mod(module) = item else {
            continue;
        };
        let name = syn::ext::IdentExt::unraw(&module.ident).to_string();
        let here = if dir.is_empty() {
            name.clone()
        } else {
            format!("{dir}/{name}")
        };
        match &module.content {
            Some((_, inner)) => declared(inner, &here, out),
            None => {
                out.insert(format!("{here}.rs"));
                out.insert(format!("{here}/mod.rs"));
            }
        }
    }
}

/// Walk the file once for the scope it is a module of (called once for each root that reaches it).
fn walk_file(
    st: &mut State,
    asts: &[Option<syn::File>],
    file: FileId,
    scope: ScopeId,
    dir: String,
) {
    let Some(ast) = &asts[file] else {
        return;
    };
    // Only `cfg` removes a whole file: an inner `#![test]` is not an attribute a module takes.
    if cfg::removed(&ast.attrs, false) {
        st.reports[file].excluded = true;
        return;
    }
    let mut walker = Collector {
        st,
        file,
        scope,
        dir,
    };
    walker.attributes(&ast.attrs);
    for item in &ast.items {
        walker.visit_item(item);
    }
}

fn drain(st: &mut State, asts: &[Option<syn::File>]) {
    while let Some((file, scope, dir)) = st.pending.pop() {
        walk_file(st, asts, file, scope, dir);
    }
}

fn new_root(st: &mut State, root: Option<ScopeId>, parent: Option<ScopeId>) -> ScopeId {
    let id = st.model.add_scope(Scope {
        mod_parent: parent,
        ..Scope::default()
    });
    st.model.scopes[id].module = id;
    st.model.scopes[id].root = root.unwrap_or(id);
    id
}

/// Scan the sources of one crate: `sources` maps a path relative to the crate directory
/// (`src/lib.rs`, `build.rs`) to the text of the file.
pub fn scan_sources(
    sources: &BTreeMap<String, String>,
    options: &Options,
) -> BTreeMap<String, FileReport> {
    let mut st = scan_pass(sources, options, true);
    // `#[test]` drops a function from the scan only where `test` is the compiler's attribute. If
    // any scope of the crate can reach an item named `test` or `bench` through an import or a
    // glob, the attribute may be someone else's: the crate is walked again with it read as an
    // ordinary attribute, so the code under it counts.
    let shadowed = (0..st.model.scopes.len()).any(|scope| {
        ["test", "bench"].iter().any(|name| {
            !st.model
                .resolve(scope, &[name.to_string()])
                .paths
                .is_empty()
        })
    });
    if shadowed {
        st = scan_pass(sources, options, false);
    }
    let mut reports: BTreeMap<String, FileReport> =
        st.files.iter().cloned().zip(st.reports).collect();
    for script in &options.build_scripts {
        if let (Some(report), Some(text)) = (reports.get_mut(script), sources.get(script)) {
            report.refusals.extend(build_script::refusals(text));
        }
    }
    reports
}

fn scan_pass(sources: &BTreeMap<String, String>, options: &Options, test_builtin: bool) -> State {
    let mut st = State {
        model: Model {
            scopes: Vec::new(),
            externs: options.externs.clone(),
        },
        files: sources.keys().cloned().collect(),
        reports: Vec::new(),
        occs: Vec::new(),
        index: HashMap::new(),
        file_scope: HashMap::new(),
        pending: Vec::new(),
        test_builtin,
    };
    let mut asts: Vec<Option<syn::File>> = Vec::new();
    let mut parsed = Vec::new();
    for (id, (rel, text)) in sources.iter().enumerate() {
        st.index.insert(rel.clone(), id);
        st.reports.push(FileReport::default());
        match syn::parse_file(text) {
            Ok(file) => {
                asts.push(Some(file));
                parsed.push(true);
            }
            Err(error) => {
                st.reports[id].refusals.insert(format!(
                    "cannot be parsed ({error}), so the scan cannot read it"
                ));
                asts.push(None);
                parsed.push(false);
            }
        }
    }

    // Which module files some `mod x;` names, live or not: the others are not declared anywhere.
    let mut named = BTreeSet::new();
    for (id, rel) in st.files.clone().iter().enumerate() {
        if let Some(ast) = &asts[id] {
            declared(
                &ast.items,
                &module_dir(rel, is_root_path(rel, options)),
                &mut named,
            );
        }
    }

    // The crate roots first (the library before the binaries), each its own module tree.
    let mut roots: Vec<FileId> = (0..st.files.len())
        .filter(|&id| is_root_path(&st.files[id], options))
        .collect();
    roots.sort_by_key(|&id| {
        let rel = st.files[id].as_str();
        (rel != "src/lib.rs", rel != "src/main.rs", rel.to_string())
    });
    let mut main_root: Option<ScopeId> = None;
    for &id in &roots {
        let scope = new_root(&mut st, None, None);
        st.file_scope.insert((id, scope), scope);
        let rel = st.files[id].clone();
        if main_root.is_none() && (rel == "src/lib.rs" || rel == "src/main.rs") {
            main_root = Some(scope);
        }
        walk_file(&mut st, &asts, id, scope, module_dir(&rel, true));
        drain(&mut st, &asts);
    }
    // A file is reached by every root that declares it, so the walk above ran once for each.
    let reached: HashSet<FileId> = st.file_scope.keys().map(|&(file, _)| file).collect();

    // A file no `mod x;` names is not compiled, but it is scanned: it would be the moment a
    // declaration is added. Its `crate::` is the library's.
    for id in 0..st.files.len() {
        let rel = st.files[id].clone();
        if reached.contains(&id) || named.contains(&rel) {
            continue;
        }
        let scope = new_root(&mut st, main_root, main_root);
        st.file_scope.insert((id, scope), scope);
        walk_file(&mut st, &asts, id, scope, module_dir(&rel, false));
        drain(&mut st, &asts);
    }
    let reached: HashSet<FileId> = st.file_scope.keys().map(|&(file, _)| file).collect();

    // What is left was declared only where it is not compiled outside a test build.
    for (id, was_parsed) in parsed.iter().enumerate() {
        if *was_parsed && !reached.contains(&id) {
            st.reports[id].excluded = true;
        }
    }

    // Resolve every name written. A macro call adds the names in its arguments as it is read.
    let mut next = 0;
    while next < st.occs.len() {
        let occ = st.occs[next].clone();
        next += 1;
        resolve(&mut st, &occ);
    }

    // A glob of libc or windows_sys is refused and the items must be named. Every name the glob
    // could supply is asked of it (the alias `l` of `use libc as l; use libc::*;` among them),
    // and those answers are not worth a refusal of their own: the file is refused already, and
    // once the items are named the names that are left are read.
    for report in &mut st.reports {
        for krate in FFI_CRATES {
            let glob = format!("imports {krate} with a glob");
            if report.refusals.iter().any(|r| r.starts_with(&glob)) {
                let names = format!("names {krate}::");
                report.refusals.retain(|r| !r.starts_with(&names));
            }
        }
    }

    st
}

fn resolved(st: &mut State, occ: &Occ) -> Vec<Vec<String>> {
    let resolution = st.model.resolve(occ.scope, &occ.segs);
    if resolution.exhausted {
        st.reports[occ.file].refusals.insert(
            "has a name the scan could not resolve within its step limit, so it cannot be read"
                .to_string(),
        );
    }
    resolution.paths.into_iter().collect()
}

fn resolve(st: &mut State, occ: &Occ) {
    match &occ.kind {
        OccKind::Path | OccKind::Use => {
            for path in resolved(st, occ) {
                classify(&mut st.reports[occ.file], &path);
            }
        }
        OccKind::Glob => {
            for path in resolved(st, occ) {
                classify(&mut st.reports[occ.file], &path);
                if FFI_CRATES.contains(&path[0].as_str()) {
                    st.reports[occ.file].refusals.insert(format!(
                        "imports {} with a glob, so what it calls cannot be read from the file; name the items",
                        path[0]
                    ));
                }
            }
        }
        OccKind::Macro(tokens) => macro_call(st, occ, tokens),
    }
}

const ASSEMBLY: &str = "uses inline assembly, which can make any system call";

/// What a resolved external path counts as: the crate it is in, the capability it has, and what is
/// refused about it.
fn classify(report: &mut FileReport, path: &[String]) {
    let root = path[0].as_str();
    if !SYSTEM_CRATES.contains(&root) {
        report.crates.insert(root.to_string());
    }
    for cap in tables::capabilities_of(path) {
        report.capabilities.insert(cap);
    }
    match root {
        "libc" => {
            if let Some(name) = path.get(1) {
                if !tables::libc_known(name) {
                    report.refusals.insert(format!(
                        "names {}, which is neither a libc function the scan classifies nor a type or a constant; classify it in rust/ds-kernel-scan/src/tables.rs first",
                        path.join("::")
                    ));
                }
            }
        }
        "windows_sys" => {
            if !tables::windows_allowed(&path[1..]) {
                let allowed = tables::WINDOWS_ALLOWED
                    .iter()
                    .map(|(prefix, _)| prefix.join("::"))
                    .collect::<Vec<_>>()
                    .join(", ");
                report.refusals.insert(format!(
                    "names {}, which is not one of the windows_sys modules the policy reads ({allowed})",
                    path.join("::")
                ));
            }
        }
        "std" | "core"
            if path.get(1).map(String::as_str) == Some("arch")
                && path
                    .last()
                    .is_some_and(|n| matches!(n.as_str(), "asm" | "global_asm" | "naked_asm")) =>
        {
            report.refusals.insert(ASSEMBLY.to_string());
        }
        _ => {}
    }
}

const REDIRECT: &str =
    "takes source from elsewhere with #[path] or include! (also behind cfg_attr), which the scan cannot follow";

fn macro_call(st: &mut State, occ: &Occ, tokens: &TokenStream) {
    let mut candidates = resolved(st, occ);
    for path in &candidates {
        classify(&mut st.reports[occ.file], path);
    }
    let written = occ.segs.join("::");
    let mut assumed = false;
    if candidates.is_empty() {
        // A bare name that nothing imported is the standard library's macro of that name.
        match occ.segs.as_slice() {
            [name] => {
                candidates.push(vec!["std".to_string(), name.clone()]);
                assumed = true;
            }
            _ => {
                st.reports[occ.file].refusals.insert(format!(
                    "invokes `{written}!`, which resolves to no macro the scan can name, so it cannot be read"
                ));
                return;
            }
        }
    }
    for path in candidates {
        let named = path.join("::");
        let Some(grammar) = macros::grammar_of(&path) else {
            let which = if assumed || named == written {
                String::new()
            } else {
                format!(" (which resolves to `{named}`)")
            };
            st.reports[occ.file].refusals.insert(format!(
                "invokes `{written}!`{which}, a macro the scan does not read: it may expand to any code. The scan reads the standard macros it has a grammar for (format!, assert!, vec!, matches!, include_str! and the like), serde_json::json! and rusqlite::params!"
            ));
            continue;
        };
        match grammar {
            Grammar::Silent => {}
            Grammar::Include => {
                st.reports[occ.file].refusals.insert(REDIRECT.to_string());
            }
            Grammar::Assembly => {
                st.reports[occ.file].refusals.insert(ASSEMBLY.to_string());
            }
            Grammar::IncludeData(name) => include_data(st, occ, tokens, name),
            _ => match macros::parse(grammar, tokens.clone()) {
                Ok(parsed) => {
                    let mut walker = Collector {
                        st,
                        file: occ.file,
                        scope: occ.scope,
                        dir: String::new(),
                    };
                    for expr in &parsed.exprs {
                        walker.visit_expr(expr);
                    }
                    for pat in &parsed.pats {
                        walker.visit_pat(pat);
                    }
                }
                Err(error) => {
                    st.reports[occ.file].refusals.insert(format!(
                        "invokes `{named}!` with arguments the scan could not read as code ({error})"
                    ));
                }
            },
        }
    }
}

/// `path` with `.` and `..` resolved, the way `posixpath.normpath` does; a `..` that has nothing to
/// go back to is kept.
fn normalize(path: &str) -> String {
    let mut out: Vec<&str> = Vec::new();
    for part in path.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                if out.last().is_some_and(|last| *last != "..") {
                    out.pop();
                } else {
                    out.push("..");
                }
            }
            other => out.push(other),
        }
    }
    out.join("/")
}

fn include_data(st: &mut State, occ: &Occ, tokens: &TokenStream, name: &str) {
    let tail = "an embedded file must be a literal path to a file inside the crate";
    let Some(given) = macros::include_literal(tokens.clone()) else {
        st.reports[occ.file].refusals.insert(format!(
            "has {name}! with a path that is not a plain string literal; {tail}"
        ));
        return;
    };
    let raw = given.replace('\\', "/");
    let drive =
        raw.len() >= 2 && raw.as_bytes()[0].is_ascii_alphabetic() && raw.as_bytes()[1] == b':';
    if raw.starts_with('/') || drive {
        st.reports[occ.file].refusals.insert(format!(
            "has {name}!(\"{given}\") with an absolute path; {tail}"
        ));
        return;
    }
    let here = parent_dir(&st.files[occ.file]);
    let target = normalize(&if here.is_empty() {
        raw
    } else {
        format!("{here}/{raw}")
    });
    if target == ".." || target.starts_with("../") {
        st.reports[occ.file].refusals.insert(format!(
            "has {name}!(\"{given}\") that reaches outside the crate; {tail}"
        ));
    }
}

/// The kind of an entry, from its own metadata (a link is not followed).
fn kind_of(path: &Path) -> std::io::Result<layout::Kind> {
    let file_type = std::fs::symlink_metadata(path)?.file_type();
    Ok(if file_type.is_symlink() {
        layout::Kind::Link
    } else if file_type.is_dir() {
        layout::Kind::Dir
    } else if file_type.is_file() {
        layout::Kind::File
    } else {
        layout::Kind::Other
    })
}

/// The entries of `dir` (`rel` is its path from the crate directory), sorted by name.
fn list(
    dir: &Path,
    rel: &str,
) -> std::io::Result<Vec<(String, std::path::PathBuf, layout::Entry)>> {
    let mut entries: Vec<_> = std::fs::read_dir(dir)?.collect::<Result<_, _>>()?;
    entries.sort_by_key(|e| e.file_name());
    let mut out = Vec::new();
    for entry in entries {
        let name = entry.file_name().to_string_lossy().into_owned();
        let path = entry.path();
        let here = if rel.is_empty() {
            name.clone()
        } else {
            format!("{rel}/{name}")
        };
        let kind = kind_of(&path)?;
        out.push((name, path, layout::Entry { path: here, kind }));
    }
    Ok(out)
}

/// Read every file under `dir` whose name ends in exactly `.rs`, and record every name met (a link
/// is recorded and not followed, a directory too deep is recorded and not listed).
fn read_tree(
    dir: &Path,
    rel: &str,
    depth: usize,
    out: &mut BTreeMap<String, String>,
    names: &mut Vec<layout::Entry>,
) -> std::io::Result<()> {
    for (name, path, mut entry) in list(dir, rel)? {
        match entry.kind {
            layout::Kind::Dir if depth >= layout::MAX_DEPTH => entry.kind = layout::Kind::Deep,
            layout::Kind::Dir => {
                let here = entry.path.clone();
                names.push(entry);
                read_tree(&path, &here, depth + 1, out, names)?;
                continue;
            }
            layout::Kind::File if name.ends_with(".rs") => {
                out.insert(entry.path.clone(), std::fs::read_to_string(&path)?);
            }
            _ => {}
        }
        names.push(entry);
    }
    Ok(())
}

/// What the scan of one crate directory found: a report for each file it read, and the names
/// (`layout.rs`) under the crate that a file system could spell as another file.
pub struct DirScan {
    pub files: BTreeMap<String, FileReport>,
    pub layout: BTreeSet<String>,
}

/// Scan the crate in `dir`: every `.rs` file under `src/`, and the `extra` files (a build script).
/// `build_scripts` are the files that are build scripts; one that is not in `extra` is read too.
pub fn scan_dir(
    dir: &Path,
    extra: &[String],
    build_scripts: &[String],
    externs: HashMap<String, String>,
) -> std::io::Result<DirScan> {
    let mut sources = BTreeMap::new();
    let mut names: Vec<layout::Entry> = list(dir, "")?.into_iter().map(|(_, _, e)| e).collect();
    let src = dir.join("src");
    if src.is_dir() {
        read_tree(&src, "src", 0, &mut sources, &mut names)?;
    }
    // Each directory above a script outside `src/` (the crate directory is listed already): cargo
    // opens the script by the path the manifest gives, so a sibling of any part of it spelled
    // another way is what a case-insensitive file system could answer.
    let mut beside = BTreeSet::new();
    for file in extra.iter().chain(build_scripts) {
        let parent = parent_dir(file);
        if parent == "src" || parent.starts_with("src/") {
            continue;
        }
        let mut above = String::new();
        for part in parent.split('/').filter(|part| !part.is_empty()) {
            if !above.is_empty() {
                above.push('/');
            }
            above.push_str(part);
            beside.insert(above.clone());
        }
    }
    for parent in beside {
        let listing = dir.join(&parent);
        if listing.is_dir() {
            names.extend(list(&listing, &parent)?.into_iter().map(|(_, _, e)| e));
        }
    }
    let scripts: Vec<String> = extra.iter().chain(build_scripts).cloned().collect();
    for file in &scripts {
        sources.insert(file.clone(), std::fs::read_to_string(dir.join(file))?);
    }
    let options = Options {
        externs,
        roots: extra.to_vec(),
        build_scripts: build_scripts.to_vec(),
    };
    let mut layout = layout::problems(&names, &scripts);
    // The crate directory itself: `list` above followed it, so a link here is read as the directory
    // it points at, while a checkout that cannot make links writes a text file in its place.
    if kind_of(dir)? == layout::Kind::Link {
        layout.insert(layout::ROOT_LINK.to_string());
    }
    Ok(DirScan {
        files: scan_sources(&sources, &options),
        layout,
    })
}
