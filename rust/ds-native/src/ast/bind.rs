//! The names a function binds itself, which normalisation renames. Python's
//! `pyfunctions._bound_names` is the model: parameters, assignment and loop targets, `as`
//! targets, nested definitions and imports, minus what `global` / `nonlocal` hands back.

use std::collections::HashSet;

use tree_sitter::Node;

use super::lang::Lang;

fn text<'a>(n: Node<'_>, src: &'a [u8]) -> &'a str {
    n.utf8_text(src).unwrap_or("")
}

use super::tree::{children, named_children as named};

fn descendants<'t>(root: Node<'t>, f: &mut impl FnMut(Node<'t>)) {
    let mut stack = vec![root];
    while let Some(n) = stack.pop() {
        f(n);
        stack.extend(children(n));
    }
}

pub(crate) fn bound_names(lang: Lang, func: Node<'_>, src: &[u8]) -> HashSet<String> {
    let mut bound = HashSet::new();
    let mut outer = HashSet::new();
    match lang {
        Lang::Python => python(func, src, &mut bound, &mut outer),
        Lang::Rust => rust(func, src, &mut bound),
        _ => script(func, src, &mut bound),
    }
    bound.retain(|n| !outer.contains(n));
    bound
}

// ---- Python ---------------------------------------------------------------------------------

fn py_store(n: Node<'_>, src: &[u8], out: &mut HashSet<String>) {
    match n.kind() {
        "identifier" => {
            out.insert(text(n, src).to_string());
        }
        "pattern_list"
        | "tuple_pattern"
        | "list_pattern"
        | "list_splat_pattern"
        | "expression_list"
        | "tuple"
        | "list"
        | "parenthesized_expression"
        | "splat_pattern"
        | "as_pattern_target" => {
            for c in named(n) {
                py_store(c, src, out);
            }
        }
        _ => {}
    }
}

fn py_param(n: Node<'_>, src: &[u8], out: &mut HashSet<String>) {
    match n.kind() {
        "identifier" => {
            out.insert(text(n, src).to_string());
        }
        "default_parameter" | "typed_default_parameter" => {
            if let Some(name) = n.child_by_field_name("name") {
                py_param(name, src, out);
            }
        }
        "typed_parameter" | "list_splat_pattern" | "dictionary_splat_pattern" => {
            if let Some(first) = named(n).next() {
                py_param(first, src, out);
            }
        }
        "tuple_pattern" | "list_pattern" => {
            for c in named(n) {
                py_param(c, src, out);
            }
        }
        _ => {}
    }
}

fn py_import_root(n: Node<'_>, src: &[u8], out: &mut HashSet<String>) {
    match n.kind() {
        "aliased_import" => {
            if let Some(alias) = n.child_by_field_name("alias") {
                out.insert(text(alias, src).to_string());
            } else if let Some(name) = n.child_by_field_name("name") {
                py_import_root(name, src, out);
            }
        }
        "dotted_name" => {
            if let Some(first) = named(n).next() {
                out.insert(text(first, src).to_string());
            }
        }
        _ => {}
    }
}

fn python(func: Node<'_>, src: &[u8], bound: &mut HashSet<String>, outer: &mut HashSet<String>) {
    let func_id = func.id();
    descendants(func, &mut |n| match n.kind() {
        "parameters" | "lambda_parameters" => {
            for c in named(n) {
                py_param(c, src, bound);
            }
        }
        "assignment" | "augmented_assignment" => {
            if let Some(l) = n.child_by_field_name("left") {
                py_store(l, src, bound);
            }
        }
        "for_statement" | "for_in_clause" => {
            if let Some(l) = n.child_by_field_name("left") {
                py_store(l, src, bound);
            }
        }
        "named_expression" => {
            if let Some(name) = n.child_by_field_name("name") {
                py_store(name, src, bound);
            }
        }
        "as_pattern" => {
            if let Some(alias) = n.child_by_field_name("alias") {
                py_store(alias, src, bound);
            } else if let Some(last) = named(n).last() {
                py_store(last, src, bound);
            }
        }
        "delete_statement" => {
            for c in named(n) {
                py_store(c, src, bound);
            }
        }
        "function_definition" | "class_definition" if n.id() != func_id => {
            if let Some(name) = n.child_by_field_name("name") {
                bound.insert(text(name, src).to_string());
            }
        }
        "global_statement" | "nonlocal_statement" => {
            for c in named(n) {
                if c.kind() == "identifier" {
                    outer.insert(text(c, src).to_string());
                }
            }
        }
        "import_statement" | "import_from_statement" => {
            let module = n.child_by_field_name("module_name").map(|m| m.id());
            for c in named(n) {
                if Some(c.id()) != module {
                    py_import_root(c, src, bound);
                }
            }
        }
        _ => {}
    });
}

// ---- JavaScript / TypeScript ------------------------------------------------------------------

fn script_pattern(n: Node<'_>, src: &[u8], out: &mut HashSet<String>) {
    match n.kind() {
        "identifier" | "shorthand_property_identifier_pattern" => {
            out.insert(text(n, src).to_string());
        }
        "required_parameter" | "optional_parameter" => {
            if let Some(p) = n.child_by_field_name("pattern") {
                script_pattern(p, src, out);
            }
        }
        "assignment_pattern" | "object_assignment_pattern" => {
            if let Some(l) = n.child_by_field_name("left") {
                script_pattern(l, src, out);
            }
        }
        "pair_pattern" => {
            if let Some(v) = n.child_by_field_name("value") {
                script_pattern(v, src, out);
            }
        }
        "array_pattern" | "object_pattern" | "rest_pattern" | "parenthesized_expression" => {
            for c in named(n) {
                script_pattern(c, src, out);
            }
        }
        _ => {}
    }
}

fn script(func: Node<'_>, src: &[u8], bound: &mut HashSet<String>) {
    let func_id = func.id();
    descendants(func, &mut |n| match n.kind() {
        "formal_parameters" => {
            for c in named(n) {
                script_pattern(c, src, bound);
            }
        }
        "arrow_function" => {
            if let Some(p) = n.child_by_field_name("parameter") {
                script_pattern(p, src, bound);
            }
        }
        "variable_declarator" => {
            if let Some(name) = n.child_by_field_name("name") {
                script_pattern(name, src, bound);
            }
        }
        "catch_clause" => {
            if let Some(p) = n.child_by_field_name("parameter") {
                script_pattern(p, src, bound);
            }
        }
        "for_in_statement" => {
            if let Some(l) = n.child_by_field_name("left") {
                script_pattern(l, src, bound);
            }
        }
        "function_declaration" | "generator_function_declaration" | "class_declaration"
            if n.id() != func_id =>
        {
            if let Some(name) = n.child_by_field_name("name") {
                bound.insert(text(name, src).to_string());
            }
        }
        _ => {}
    });
}

// ---- Rust ---------------------------------------------------------------------------------------

fn rust_pattern(n: Node<'_>, src: &[u8], out: &mut HashSet<String>) {
    match n.kind() {
        "identifier" => {
            let t = text(n, src);
            if t.chars()
                .next()
                .is_some_and(|c| c.is_lowercase() || c == '_')
            {
                out.insert(t.to_string());
            }
        }
        "shorthand_field_identifier" => {
            out.insert(text(n, src).to_string());
        }
        "scoped_identifier"
        | "type_identifier"
        | "scoped_type_identifier"
        | "field_identifier"
        | "generic_type" => {}
        _ => {
            for c in named(n) {
                rust_pattern(c, src, out);
            }
        }
    }
}

fn rust(func: Node<'_>, src: &[u8], bound: &mut HashSet<String>) {
    let func_id = func.id();
    descendants(func, &mut |n| match n.kind() {
        "parameter" | "let_declaration" | "for_expression" | "let_condition" => {
            if let Some(p) = n.child_by_field_name("pattern") {
                rust_pattern(p, src, bound);
            }
        }
        "closure_parameters" => {
            for c in named(n) {
                rust_pattern(c, src, bound);
            }
        }
        "match_pattern" => {
            for c in named(n) {
                rust_pattern(c, src, bound);
            }
        }
        "function_item" if n.id() != func_id => {
            if let Some(name) = n.child_by_field_name("name") {
                bound.insert(text(name, src).to_string());
            }
        }
        _ => {}
    });
}
