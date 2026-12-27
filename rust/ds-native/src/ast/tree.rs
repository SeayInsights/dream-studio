//! The normalised tree a function is hashed and compared through.
//!
//! [`Builder`] copies a tree-sitter subtree into an owned [`N`], dropping and renaming as the
//! mode says: `Full` keeps everything but comments, `Body` also drops the docstring of the
//! function itself, `Norm` drops what does not change behaviour (see the module docs of `ast`).

use std::collections::{HashMap, HashSet, VecDeque};
use std::fmt::Write;

use sha2::{Digest, Sha256};
use tree_sitter::Node;

use super::{lang::Lang, AstError, MAX_DEPTH};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum Mode {
    Full,
    Body,
    Norm,
}

/// One node of the owned tree: a named node (`kind`, children), a named leaf (`kind`, `text`),
/// or an anonymous token (`kind` empty, `text`).
pub(crate) struct N {
    pub kind: String,
    pub text: Option<String>,
    pub kids: Vec<N>,
}

impl N {
    pub fn node(kind: &str, kids: Vec<N>) -> N {
        N {
            kind: kind.into(),
            text: None,
            kids,
        }
    }

    pub fn leaf(kind: &str, text: &str) -> N {
        N {
            kind: kind.into(),
            text: Some(text.into()),
            kids: Vec::new(),
        }
    }

    pub fn token(text: &str) -> N {
        N::leaf("", text)
    }

    fn write(&self, out: &mut String) {
        match (&self.text, self.kind.is_empty()) {
            (Some(t), true) => {
                let _ = write!(out, "{t:?}");
            }
            (Some(t), false) => {
                let _ = write!(out, "({} {t:?})", self.kind);
            }
            (None, _) => {
                out.push('(');
                out.push_str(&self.kind);
                for k in &self.kids {
                    out.push(' ');
                    k.write(out);
                }
                out.push(')');
            }
        }
    }

    pub fn digest(&self) -> String {
        let mut s = String::new();
        self.write(&mut s);
        let mut h = Sha256::new();
        h.update(s.as_bytes());
        h.finalize().iter().fold(String::new(), |mut acc, b| {
            let _ = write!(acc, "{b:02x}");
            acc
        })
    }

    /// Kinds of the named nodes in breadth-first order, as `ast.walk` visits them.
    pub fn kinds_bfs(&self) -> Vec<&str> {
        let mut out = Vec::new();
        let mut queue = VecDeque::from([self]);
        while let Some(n) = queue.pop_front() {
            if !n.kind.is_empty() {
                out.push(n.kind.as_str());
            }
            queue.extend(n.kids.iter());
        }
        out
    }
}

/// A function found in a file, ready to be built into a tree.
pub(crate) struct Unit<'t> {
    pub qualname: String,
    /// The node the decorators hang off (a Python `decorated_definition`), else `func`.
    pub outer: Node<'t>,
    pub func: Node<'t>,
    pub start_line: usize,
    pub end_line: usize,
    pub params: Vec<String>,
}

pub(crate) struct Builder<'a> {
    pub lang: Lang,
    pub src: &'a [u8],
    pub mode: Mode,
    bound: HashSet<String>,
    names: HashMap<String, String>,
    func_id: usize,
    name_id: Option<usize>,
}

fn text<'a>(n: Node<'_>, src: &'a [u8]) -> &'a str {
    n.utf8_text(src).unwrap_or("")
}

fn field_is(parent: Node<'_>, field: &str, n: Node<'_>) -> bool {
    parent
        .child_by_field_name(field)
        .is_some_and(|c| c.id() == n.id())
}

impl<'a> Builder<'a> {
    pub fn new(lang: Lang, src: &'a [u8], mode: Mode, unit: &Unit<'_>) -> Self {
        let bound = if mode == Mode::Norm {
            super::bind::bound_names(lang, unit.func, src)
        } else {
            HashSet::new()
        };
        Builder {
            lang,
            src,
            mode,
            bound,
            names: HashMap::new(),
            func_id: unit.func.id(),
            name_id: unit.func.child_by_field_name("name").map(|n| n.id()),
        }
    }

    fn rename(&mut self, t: &str) -> String {
        if !self.bound.contains(t) {
            return t.to_string();
        }
        let n = self.names.len();
        self.names
            .entry(t.to_string())
            .or_insert_with(|| format!("v{n}"))
            .clone()
    }

    fn renamable(&self, n: Node<'_>) -> bool {
        if n.kind() != "identifier" {
            return false;
        }
        let Some(p) = n.parent() else { return true };
        match self.lang {
            Lang::Python => {
                !(p.kind() == "attribute" && field_is(p, "attribute", n))
                    && !(p.kind() == "keyword_argument" && field_is(p, "name", n))
                    && !matches!(p.kind(), "dotted_name" | "relative_import")
            }
            Lang::Rust => !(p.kind() == "macro_invocation" && field_is(p, "macro", n)),
            _ => true,
        }
    }

    /// The tree of the function itself, rooted at a `function` node whatever the language.
    pub fn unit(&mut self, unit: &Unit<'_>) -> Result<N, AstError> {
        let f = unit.func;
        let mut kids = Vec::new();
        let norm = self.mode == Mode::Norm;
        match self.lang {
            Lang::Python => {
                if f.kind() == "lambda" {
                    let params = match f.child_by_field_name("parameters") {
                        Some(p) => self.build(p, 1)?.map(|mut n| {
                            n.kind = "parameters".into();
                            n
                        }),
                        None => Some(N::node("parameters", vec![])),
                    };
                    kids.extend(params);
                    let body = f.child_by_field_name("body").ok_or(AstError::Syntax {
                        line: f.start_position().row + 1,
                    })?;
                    let expr = self.build(body, 1)?.into_iter().collect();
                    kids.push(N::node(
                        "block",
                        vec![N::node("return_statement", returned(expr))],
                    ));
                    return Ok(N::node("function", kids));
                }
                if unit.outer.id() != f.id() {
                    for c in children(unit.outer) {
                        if c.kind() == "decorator" {
                            kids.extend(self.build(c, 1)?);
                        }
                    }
                }
                if children(f).any(|c| !c.is_named() && c.kind() == "async") {
                    kids.push(N::token("async"));
                }
                kids.push(self.name_leaf(f));
                if let Some(p) = f.child_by_field_name("parameters") {
                    kids.extend(self.build(p, 1)?);
                }
                if !norm {
                    if let Some(r) = f.child_by_field_name("return_type") {
                        kids.extend(self.build(r, 1)?);
                    }
                }
                if let Some(b) = f.child_by_field_name("body") {
                    kids.extend(self.build(b, 1)?);
                }
            }
            Lang::Rust => {
                kids.push(self.name_leaf(f));
                for c in named_children(f) {
                    let skip = c.id() == f.child_by_field_name("name").map_or(0, |n| n.id())
                        || (norm && c.kind() == "visibility_modifier");
                    if !skip {
                        kids.extend(self.build(c, 1)?);
                    }
                }
            }
            _ => {
                for c in children(f) {
                    if !c.is_named() && matches!(c.kind(), "async" | "*" | "static" | "get" | "set")
                    {
                        kids.push(N::token(c.kind()));
                    }
                }
                kids.push(self.name_leaf(f));
                if let Some(p) = f.child_by_field_name("parameters") {
                    kids.extend(self.build(p, 1)?);
                } else if let Some(p) = f.child_by_field_name("parameter") {
                    kids.push(N::node(
                        "formal_parameters",
                        self.build(p, 1)?.into_iter().collect(),
                    ));
                } else {
                    kids.push(N::node("formal_parameters", vec![]));
                }
                if let Some(b) = f.child_by_field_name("body") {
                    if b.kind() == "statement_block" {
                        kids.extend(self.build(b, 1)?);
                    } else {
                        let expr = self.build(b, 1)?.into_iter().collect();
                        kids.push(N::node(
                            "statement_block",
                            vec![
                                N::token("{"),
                                N::node("return_statement", returned(expr)),
                                N::token("}"),
                            ],
                        ));
                    }
                }
            }
        }
        Ok(N::node("function", kids))
    }

    fn name_leaf(&self, f: Node<'_>) -> N {
        if self.mode == Mode::Norm {
            return N::leaf("name", "_");
        }
        let t = f
            .child_by_field_name("name")
            .map_or("", |n| text(n, self.src));
        N::leaf("name", t)
    }

    /// An import as `ast` has it: each name an `alias(name, asname)`, the module (with its
    /// relative dots) as written. A plain import binds the first component of its name, so its
    /// `asname` is that name renamed, which makes `from m import x` and `from m import x as y`
    /// the same thing once `x` and `y` are locals.
    fn import(&mut self, n: Node<'_>) -> N {
        let module = n.child_by_field_name("module_name");
        let mut kids = Vec::new();
        if n.kind() == "import_from_statement" {
            kids.push(N::leaf("module", module.map_or("", |m| text(m, self.src))));
        }
        for c in named_children(n) {
            if Some(c.id()) == module.map(|m| m.id()) {
                continue;
            }
            let (name, alias) = match c.kind() {
                "dotted_name" => (text(c, self.src), None),
                "aliased_import" => (
                    c.child_by_field_name("name")
                        .map_or("", |x| text(x, self.src)),
                    c.child_by_field_name("alias").map(|x| text(x, self.src)),
                ),
                "wildcard_import" => ("*", None),
                _ => continue,
            };
            let bound_as = alias.unwrap_or_else(|| name.split('.').next().unwrap_or(name));
            let asname = self.rename(bound_as);
            kids.push(N::node(
                "alias",
                vec![N::leaf("name", name), N::leaf("asname", &asname)],
            ));
        }
        N::node(
            if n.kind() == "import_statement" {
                "import"
            } else {
                "import_from"
            },
            kids,
        )
    }

    fn is_docstring(&self, stmt: Node<'_>) -> bool {
        if stmt.kind() != "expression_statement" || stmt.named_child_count() != 1 {
            return false;
        }
        let Some(e) = stmt.named_child(0) else {
            return false;
        };
        let plain = |s: Node<'_>| {
            s.kind() == "string"
                && !named_children(s).any(|c| c.kind() == "interpolation")
                && named_children(s)
                    .find(|c| c.kind() == "string_start")
                    .map(|c| text(c, self.src).to_ascii_lowercase())
                    .is_some_and(|p| !p.contains('b') && !p.contains('f'))
        };
        match e.kind() {
            "string" => plain(e),
            "concatenated_string" => named_children(e).all(plain),
            _ => false,
        }
    }

    fn strips_docstring(&self, owner: Node<'_>) -> bool {
        match self.mode {
            Mode::Full => false,
            Mode::Body => owner.id() == self.func_id,
            Mode::Norm => true,
        }
    }

    pub fn build(&mut self, n: Node<'_>, depth: usize) -> Result<Option<N>, AstError> {
        if depth > MAX_DEPTH {
            return Err(AstError::TooDeep);
        }
        let kind = n.kind();
        if self.lang.is_comment(kind) {
            return Ok(None);
        }
        let norm = self.mode == Mode::Norm;
        if !n.is_named() {
            let t = text(n, self.src);
            // A zero-width token is the grammar's automatic semicolon; a `;` after a JavaScript
            // statement does not change what it does.
            if t.is_empty() || (norm && self.lang.is_script() && t == ";") {
                return Ok(None);
            }
            return Ok(Some(N::token(t)));
        }
        if norm && self.lang.is_script() && is_type_kind(kind) {
            return Ok(None);
        }
        if self.name_id == Some(n.id()) {
            return Ok(Some(if norm {
                N::leaf(kind, "_")
            } else {
                N::leaf(kind, text(n, self.src))
            }));
        }
        if self.lang == Lang::Python && norm {
            match kind {
                "import_statement" | "import_from_statement" => {
                    return Ok(Some(self.import(n)));
                }
                "typed_parameter" => {
                    return match named_children(n).next() {
                        Some(first) => self.build(first, depth + 1),
                        None => Ok(None),
                    };
                }
                "typed_default_parameter" => {
                    let mut kids = Vec::new();
                    kids.extend(match n.child_by_field_name("name") {
                        Some(x) => self.build(x, depth + 1)?,
                        None => None,
                    });
                    kids.push(N::token("="));
                    kids.extend(match n.child_by_field_name("value") {
                        Some(x) => self.build(x, depth + 1)?,
                        None => None,
                    });
                    return Ok(Some(N::node("default_parameter", kids)));
                }
                // `x: int` alone is a `pass` to `ast`.
                "expression_statement"
                    if n.named_child(0).is_some_and(|a| {
                        a.kind() == "assignment"
                            && a.child_by_field_name("type").is_some()
                            && a.child_by_field_name("right").is_none()
                    }) =>
                {
                    return Ok(Some(N::node("pass_statement", vec![N::token("pass")])));
                }
                "assignment" if n.child_by_field_name("type").is_some() => {
                    let ty = n.child_by_field_name("type").map(|t| t.id());
                    let mut kids = Vec::new();
                    for c in children(n) {
                        if Some(c.id()) == ty || (!c.is_named() && c.kind() == ":") {
                            continue;
                        }
                        kids.extend(self.build(c, depth + 1)?);
                    }
                    return Ok(Some(N::node("assignment", kids)));
                }
                _ => {}
            }
        }
        if n.child_count() == 0 {
            let t = text(n, self.src);
            if norm && self.renamable(n) {
                let r = self.rename(t);
                return Ok(Some(N::leaf(kind, &r)));
            }
            return Ok(Some(N::leaf(kind, t)));
        }
        let strip_doc = self.lang == Lang::Python
            && kind == "block"
            && n.parent().is_some_and(|p| {
                matches!(p.kind(), "function_definition" | "class_definition")
                    && self.strips_docstring(p)
            });
        let mut kids = Vec::new();
        let mut first_stmt = true;
        for c in children(n) {
            if strip_doc && c.is_named() && !self.lang.is_comment(c.kind()) {
                let was_first = first_stmt;
                first_stmt = false;
                if was_first && self.is_docstring(c) {
                    continue;
                }
            }
            kids.extend(self.build(c, depth + 1)?);
        }
        if strip_doc && kids.is_empty() {
            kids.push(N::node("pass_statement", vec![N::token("pass")]));
        }
        Ok(Some(N::node(kind, kids)))
    }
}

/// The children of a `return` statement that returns `expr`.
fn returned(expr: Vec<N>) -> Vec<N> {
    std::iter::once(N::token("return")).chain(expr).collect()
}

fn is_type_kind(kind: &str) -> bool {
    matches!(
        kind,
        "type_annotation"
            | "type_parameters"
            | "type_arguments"
            | "opting_type_annotation"
            | "omitting_type_annotation"
            | "asserts_annotation"
            | "type_predicate_annotation"
    )
}

pub(crate) fn children<'t>(n: Node<'t>) -> impl Iterator<Item = Node<'t>> {
    (0..n.child_count()).filter_map(move |i| n.child(i))
}

pub(crate) fn named_children<'t>(n: Node<'t>) -> impl Iterator<Item = Node<'t>> {
    (0..n.named_child_count()).filter_map(move |i| n.named_child(i))
}
