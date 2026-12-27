//! Finding the functions of a file and describing each one.

use std::collections::BTreeMap;

use tree_sitter::{Node, Parser};

use super::calls::calls_in;
use super::lang::Lang;
use super::tree::{children, named_children, Builder, Mode, Unit, N};
use super::AstError;

/// A name defined more than once in one scope keeps the first definition under the plain name and
/// gives the rest `name#2`, `name#3`, ...
pub const OCCURRENCE: char = '#';
const GRAM: usize = 3;

/// One function, as `pyfunctions.FunctionInfo` describes it.
#[derive(Clone, Debug, PartialEq)]
pub struct Function {
    pub path: String,
    pub qualname: String,
    pub start_line: usize,
    pub end_line: usize,
    pub params: Vec<String>,
    /// The function as written, docstring included, locals as named.
    pub full_hash: String,
    /// The docstring removed, locals as named.
    pub body_hash: String,
    /// Normalised: name, docstring, annotations and local names dropped.
    pub fingerprint: String,
    /// Named nodes of the normalised tree.
    pub nodes: usize,
    /// Runs of three node kinds (breadth first) of the normalised tree, with their counts.
    pub grams: BTreeMap<String, u32>,
    /// The names it calls (the last segment of each callee), sorted, without repeats.
    pub calls: Vec<String>,
}

impl Function {
    pub fn key(&self) -> (&str, &str) {
        (&self.path, &self.qualname)
    }
}

fn text<'a>(n: Node<'_>, src: &'a [u8]) -> &'a str {
    n.utf8_text(src).unwrap_or("")
}

fn first_error_line(root: Node<'_>) -> usize {
    let mut stack = vec![root];
    while let Some(n) = stack.pop() {
        if n.is_error() || n.is_missing() {
            return n.start_position().row + 1;
        }
        let kids: Vec<Node<'_>> = children(n).filter(|c| c.has_error()).collect();
        stack.extend(kids.into_iter().rev());
    }
    root.start_position().row + 1
}

/// The row of the last token of `n` that is not a comment. A grammar that takes trailing comments
/// into the enclosing block would otherwise stretch a function over them; `ast` stops at the last
/// statement.
fn last_token_row(lang: Lang, n: Node<'_>) -> usize {
    let mut node = n;
    loop {
        let last = (0..node.child_count())
            .rev()
            .filter_map(|i| node.child(i))
            .find(|c| !lang.is_comment(c.kind()) && c.start_byte() != c.end_byte());
        match last {
            Some(c) => node = c,
            None => return node.end_position().row,
        }
    }
}

struct Finder<'t, 'a> {
    lang: Lang,
    src: &'a [u8],
    units: Vec<Unit<'t>>,
    seen: BTreeMap<String, usize>,
}

impl<'t> Finder<'t, '_> {
    fn add(
        &mut self,
        qual: String,
        outer: Node<'t>,
        func: Node<'t>,
        span: Node<'t>,
        params: Vec<String>,
    ) {
        let count = self.seen.entry(qual.clone()).or_insert(0);
        *count += 1;
        let qualname = if *count == 1 {
            qual
        } else {
            format!("{qual}{OCCURRENCE}{count}")
        };
        self.units.push(Unit {
            qualname,
            outer,
            func,
            start_line: span.start_position().row + 1,
            end_line: last_token_row(self.lang, span) + 1,
            params,
        });
    }

    // ---- Python -------------------------------------------------------------------------------

    fn py_params(&self, params: Option<Node<'t>>) -> Vec<String> {
        let Some(params) = params else {
            return Vec::new();
        };
        let mut out = Vec::new();
        for p in named_children(params) {
            let name = match p.kind() {
                "identifier" => Some(p),
                "default_parameter" | "typed_default_parameter" => p.child_by_field_name("name"),
                "typed_parameter" => named_children(p)
                    .next()
                    .filter(|c| c.kind() == "identifier"),
                _ => None,
            };
            if let Some(n) = name.filter(|n| n.kind() == "identifier") {
                out.push(text(n, self.src).to_string());
            }
        }
        out
    }

    fn py_lambda_binding(&mut self, stmt: Node<'t>, prefix: &str) -> bool {
        let Some(assign) = (stmt.kind() == "expression_statement")
            .then(|| stmt.named_child(0))
            .flatten()
            .filter(|a| a.kind() == "assignment")
        else {
            return false;
        };
        let (Some(left), Some(right)) = (
            assign.child_by_field_name("left"),
            assign.child_by_field_name("right"),
        ) else {
            return false;
        };
        if left.kind() != "identifier" || right.kind() != "lambda" {
            return false;
        }
        let name = text(left, self.src);
        let params = self.py_params(right.child_by_field_name("parameters"));
        self.add(format!("{prefix}{name}"), right, right, stmt, params);
        true
    }

    fn py_visit(&mut self, node: Node<'t>, prefix: &str) {
        for stmt in named_children(node) {
            match stmt.kind() {
                "function_definition" => self.py_def(stmt, stmt, prefix),
                "decorated_definition" => {
                    if let Some(def) = stmt.child_by_field_name("definition") {
                        match def.kind() {
                            "function_definition" => self.py_def(stmt, def, prefix),
                            "class_definition" => self.py_class(def, prefix),
                            _ => {}
                        }
                    }
                }
                "class_definition" => self.py_class(stmt, prefix),
                "expression_statement" => {
                    self.py_lambda_binding(stmt, prefix);
                }
                "block"
                | "else_clause"
                | "elif_clause"
                | "except_clause"
                | "except_group_clause"
                | "finally_clause"
                | "case_clause"
                | "if_statement"
                | "for_statement"
                | "while_statement"
                | "try_statement"
                | "with_statement"
                | "match_statement" => self.py_visit(stmt, prefix),
                _ => {}
            }
        }
    }

    fn py_def(&mut self, outer: Node<'t>, def: Node<'t>, prefix: &str) {
        let name = def
            .child_by_field_name("name")
            .map_or("", |n| text(n, self.src));
        let params = self.py_params(def.child_by_field_name("parameters"));
        self.add(format!("{prefix}{name}"), outer, def, def, params);
    }

    fn py_class(&mut self, class: Node<'t>, prefix: &str) {
        let name = class
            .child_by_field_name("name")
            .map_or("", |n| text(n, self.src));
        if let Some(body) = class.child_by_field_name("body") {
            self.py_visit(body, &format!("{prefix}{name}."));
        }
    }

    // ---- JavaScript / TypeScript -------------------------------------------------------------------

    fn script_params(&self, f: Node<'t>) -> Vec<String> {
        let mut out = Vec::new();
        if let Some(p) = f.child_by_field_name("parameter") {
            out.push(text(p, self.src).to_string());
        }
        if let Some(ps) = f.child_by_field_name("parameters") {
            for p in named_children(ps) {
                let pat = p.child_by_field_name("pattern").unwrap_or(p);
                let pat = if pat.kind() == "assignment_pattern" {
                    pat.child_by_field_name("left").unwrap_or(pat)
                } else {
                    pat
                };
                out.push(text(pat, self.src).to_string());
            }
        }
        out
    }

    fn is_function_value(kind: &str) -> bool {
        matches!(
            kind,
            "arrow_function" | "function_expression" | "function" | "generator_function"
        )
    }

    fn script_visit(&mut self, node: Node<'t>, prefix: &str) {
        for stmt in named_children(node) {
            self.script_stmt(stmt, stmt, prefix);
        }
    }

    fn script_stmt(&mut self, stmt: Node<'t>, span: Node<'t>, prefix: &str) {
        match stmt.kind() {
            "function_declaration" | "generator_function_declaration" => {
                if let Some(name) = stmt.child_by_field_name("name") {
                    let params = self.script_params(stmt);
                    let q = format!("{prefix}{}", text(name, self.src));
                    self.add(q, stmt, stmt, span, params);
                }
            }
            "class_declaration" | "abstract_class_declaration" | "class" => {
                let name = stmt
                    .child_by_field_name("name")
                    .map_or("", |n| text(n, self.src));
                if let Some(body) = stmt.child_by_field_name("body") {
                    self.script_members(body, &format!("{prefix}{name}."));
                }
            }
            "lexical_declaration" | "variable_declaration" => {
                for d in named_children(stmt).filter(|d| d.kind() == "variable_declarator") {
                    let (Some(name), Some(value)) = (
                        d.child_by_field_name("name"),
                        d.child_by_field_name("value"),
                    ) else {
                        continue;
                    };
                    if name.kind() == "identifier" && Self::is_function_value(value.kind()) {
                        let params = self.script_params(value);
                        let q = format!("{prefix}{}", text(name, self.src));
                        self.add(q, value, value, stmt, params);
                    }
                }
            }
            "export_statement" => {
                if let Some(d) = stmt.child_by_field_name("declaration") {
                    self.script_stmt(d, stmt, prefix);
                } else if let Some(v) = stmt.child_by_field_name("value") {
                    if Self::is_function_value(v.kind()) {
                        let params = self.script_params(v);
                        self.add(format!("{prefix}default"), v, v, stmt, params);
                    }
                }
            }
            "internal_module" | "module" | "namespace_declaration" => {
                let name = stmt
                    .child_by_field_name("name")
                    .map_or("", |n| text(n, self.src));
                if let Some(body) = stmt.child_by_field_name("body") {
                    self.script_visit(body, &format!("{prefix}{name}."));
                }
            }
            "expression_statement" => {
                // `ns.name = function () {}` is not tracked; `internal_module` is wrapped here in TS.
                for c in named_children(stmt) {
                    if matches!(c.kind(), "internal_module" | "module") {
                        self.script_stmt(c, stmt, prefix);
                    }
                }
            }
            "statement_block" | "if_statement" | "else_clause" | "for_statement"
            | "for_in_statement" | "while_statement" | "do_statement" | "try_statement"
            | "catch_clause" | "finally_clause" | "switch_statement" | "switch_body"
            | "switch_case" | "switch_default" | "labeled_statement" | "with_statement" => {
                self.script_visit(stmt, prefix)
            }
            _ => {}
        }
    }

    fn script_members(&mut self, body: Node<'t>, prefix: &str) {
        for m in named_children(body) {
            match m.kind() {
                "method_definition" => {
                    if let (Some(name), Some(_)) =
                        (m.child_by_field_name("name"), m.child_by_field_name("body"))
                    {
                        let params = self.script_params(m);
                        let q = format!("{prefix}{}", text(name, self.src));
                        self.add(q, m, m, m, params);
                    }
                }
                "public_field_definition" | "field_definition" => {
                    let (Some(name), Some(value)) = (
                        m.child_by_field_name("name")
                            .or_else(|| m.child_by_field_name("property")),
                        m.child_by_field_name("value"),
                    ) else {
                        continue;
                    };
                    if Self::is_function_value(value.kind()) {
                        let params = self.script_params(value);
                        let q = format!("{prefix}{}", text(name, self.src));
                        self.add(q, value, value, m, params);
                    }
                }
                _ => {}
            }
        }
    }

    // ---- Rust ---------------------------------------------------------------------------------------

    fn rust_type_name(&self, ty: Node<'t>) -> String {
        match ty.kind() {
            "generic_type" => ty.child_by_field_name("type").map_or_else(
                || text(ty, self.src).to_string(),
                |t| self.rust_type_name(t),
            ),
            _ => text(ty, self.src).to_string(),
        }
    }

    fn rust_visit(&mut self, node: Node<'t>, prefix: &str) {
        for item in named_children(node) {
            match item.kind() {
                "function_item" => {
                    let name = item
                        .child_by_field_name("name")
                        .map_or("", |n| text(n, self.src));
                    let params: Vec<String> = item
                        .child_by_field_name("parameters")
                        .into_iter()
                        .flat_map(named_children)
                        .filter(|p| p.kind() == "parameter")
                        .filter_map(|p| p.child_by_field_name("pattern"))
                        .map(|p| text(p, self.src).to_string())
                        .collect();
                    self.add(format!("{prefix}{name}"), item, item, item, params);
                }
                "impl_item" => {
                    let ty = item
                        .child_by_field_name("type")
                        .map(|t| self.rust_type_name(t))
                        .unwrap_or_default();
                    if let Some(body) = item.child_by_field_name("body") {
                        self.rust_visit(body, &format!("{prefix}{ty}."));
                    }
                }
                "trait_item" | "mod_item" => {
                    let name = item
                        .child_by_field_name("name")
                        .map_or("", |n| text(n, self.src));
                    if let Some(body) = item.child_by_field_name("body") {
                        self.rust_visit(body, &format!("{prefix}{name}."));
                    }
                }
                _ => {}
            }
        }
    }
}

/// Every function of `source`, in the order they appear, named by their path within the file.
///
/// Errors when the file does not parse cleanly, as `ast.parse` raises `SyntaxError`.
pub fn extract_functions(lang: Lang, source: &str, path: &str) -> Result<Vec<Function>, AstError> {
    // Walking a deep tree recurses, and a test or a main thread has a small stack: give the walk
    // one that holds `MAX_DEPTH` levels with room to spare.
    std::thread::scope(|s| {
        std::thread::Builder::new()
            .stack_size(WORKER_STACK)
            .spawn_scoped(s, || extract(lang, source, path))
            .expect("a thread can be spawned")
            .join()
            .unwrap_or_else(|e| std::panic::resume_unwind(e))
    })
}

const WORKER_STACK: usize = 64 << 20;

fn extract(lang: Lang, source: &str, path: &str) -> Result<Vec<Function>, AstError> {
    let mut parser = Parser::new();
    parser
        .set_language(&lang.grammar())
        .map_err(|e| AstError::Grammar(e.to_string()))?;
    let src = source.as_bytes();
    let tree = parser
        .parse(src, None)
        .ok_or_else(|| AstError::Grammar("the parser gave no tree".into()))?;
    let root = tree.root_node();
    if root.has_error() {
        return Err(AstError::Syntax {
            line: first_error_line(root),
        });
    }
    let mut finder = Finder {
        lang,
        src,
        units: Vec::new(),
        seen: BTreeMap::new(),
    };
    match lang {
        Lang::Python => finder.py_visit(root, ""),
        Lang::Rust => finder.rust_visit(root, ""),
        _ => finder.script_visit(root, ""),
    }
    let _ = finder.lang;
    let mut out = Vec::with_capacity(finder.units.len());
    for unit in &finder.units {
        out.push(describe(lang, src, path, unit)?);
    }
    Ok(out)
}

fn describe(lang: Lang, src: &[u8], path: &str, unit: &Unit<'_>) -> Result<Function, AstError> {
    let build = |mode| -> Result<N, AstError> { Builder::new(lang, src, mode, unit).unit(unit) };
    let full = build(Mode::Full)?;
    let body = build(Mode::Body)?;
    let norm = build(Mode::Norm)?;
    let kinds = norm.kinds_bfs();
    let mut grams: BTreeMap<String, u32> = BTreeMap::new();
    for w in kinds.windows(GRAM) {
        *grams.entry(w.join("|")).or_insert(0) += 1;
    }
    Ok(Function {
        path: path.to_string(),
        qualname: unit.qualname.clone(),
        start_line: unit.start_line,
        end_line: unit.end_line,
        params: unit.params.clone(),
        full_hash: full.digest(),
        body_hash: body.digest(),
        fingerprint: norm.digest(),
        nodes: kinds.len(),
        grams,
        calls: calls_in(lang, unit.outer, src),
    })
}

/// Weighted Jaccard of the two functions' runs of node kinds: 1.0 identical structure, 0.0
/// nothing shared.
pub fn similarity(a: &Function, b: &Function) -> f64 {
    let mut union = 0u64;
    let mut shared = 0u64;
    for (k, &x) in &a.grams {
        let y = b.grams.get(k).copied().unwrap_or(0);
        union += u64::from(x.max(y));
        shared += u64::from(x.min(y));
    }
    for (k, &y) in &b.grams {
        if !a.grams.contains_key(k) {
            union += u64::from(y);
        }
    }
    if union == 0 {
        0.0
    } else {
        shared as f64 / union as f64
    }
}
