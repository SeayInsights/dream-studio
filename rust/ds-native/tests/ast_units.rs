//! What the function analysis finds and how it sorts functions into the same and different, per
//! language. `ast_parity.rs` checks the Python side against `pyfunctions`.

use std::collections::BTreeMap;

use ds_native::ast::{diff_functions, extract_functions, similarity, Function, Lang};

fn funcs(lang: Lang, src: &str) -> Vec<Function> {
    extract_functions(lang, src, "f").unwrap()
}

fn names(fs: &[Function]) -> Vec<&str> {
    fs.iter().map(|f| f.qualname.as_str()).collect()
}

fn by_name(fs: Vec<Function>) -> BTreeMap<String, Function> {
    fs.into_iter().map(|f| (f.qualname.clone(), f)).collect()
}

fn one(lang: Lang, src: &str) -> Function {
    let mut fs = funcs(lang, src);
    assert_eq!(fs.len(), 1, "{:?}", names(&fs));
    fs.remove(0)
}

// ---- Python -------------------------------------------------------------------------------------

#[test]
fn python_names_follow_scopes_and_repeats() {
    let fs = funcs(
        Lang::Python,
        "def a(): pass\n\
         class C:\n    def m(self, x, *rest, k=1, **kw): pass\n    class D:\n        def n(): pass\n\
         if True:\n    def a(): pass\n\
         def a(): pass\n\
         f = lambda p, q=2: p\n\
         def outer():\n    def inner(): pass\n\
         async def co(): pass\n\
         try:\n    def t(): pass\nexcept E:\n    def e(): pass\nfinally:\n    def z(): pass\n",
    );
    assert_eq!(
        names(&fs),
        ["a", "C.m", "C.D.n", "a#2", "a#3", "f", "outer", "co", "t", "e", "z"]
    );
    let m = &fs[1];
    assert_eq!(m.params, ["self", "x", "k"]);
    let f = fs.iter().find(|f| f.qualname == "f").unwrap();
    assert_eq!(f.params, ["p", "q"]);
}

#[test]
fn python_decorated_function_starts_at_def() {
    let f = one(Lang::Python, "@deco\n@other(1)\ndef g(x):\n    return x\n");
    assert_eq!((f.start_line, f.end_line), (3, 4));
}

#[test]
fn python_sameness_ignores_names_docstrings_annotations_and_layout() {
    let a = one(
        Lang::Python,
        "def f(items, limit):\n    '''Doc.'''\n    out = []\n    for it in items:\n        if it > limit:\n            out.append(it)\n    return out\n",
    );
    let b = one(
        Lang::Python,
        "def g(xs: list[int], cap: int) -> list[int]:\n    # a comment\n    res = []\n    for x in xs:\n\n        if x > cap:\n            res.append(x)\n    return res\n",
    );
    assert_eq!(a.fingerprint, b.fingerprint);
    assert_ne!(a.full_hash, b.full_hash);
    assert!(similarity(&a, &b) > 0.99);
}

#[test]
fn python_differences_that_change_behaviour_are_kept() {
    let base = "def f(a):\n    return a + 1\n";
    for other in [
        "def f(a):\n    return a - 1\n",
        "def f(a):\n    return a + 2\n",
        "def f(a):\n    return a.real + 1\n",
        "def f(a):\n    return helper(a) + 1\n",
        "@cache\ndef f(a):\n    return a + 1\n",
        "async def f(a):\n    return a + 1\n",
    ] {
        assert_ne!(
            one(Lang::Python, base).fingerprint,
            one(Lang::Python, other).fingerprint,
            "{other}"
        );
    }
}

#[test]
fn python_attribute_and_keyword_names_are_not_locals() {
    let a = one(
        Lang::Python,
        "def f(v):\n    x = v\n    return call(x, key=x)\n",
    );
    let b = one(
        Lang::Python,
        "def f(v):\n    x = v\n    return call(x, other=x)\n",
    );
    assert_ne!(a.fingerprint, b.fingerprint);
    let c = one(Lang::Python, "def f(v):\n    return v.size\n");
    let d = one(Lang::Python, "def f(v):\n    return v.length\n");
    assert_ne!(c.fingerprint, d.fingerprint);
}

#[test]
fn python_globals_keep_their_names() {
    let a = one(Lang::Python, "def f():\n    return total + 1\n");
    let b = one(Lang::Python, "def f():\n    return count + 1\n");
    assert_ne!(a.fingerprint, b.fingerprint);
}

#[test]
fn python_a_docstring_only_change_is_docs_only() {
    let before = by_name(funcs(
        Lang::Python,
        "def f():\n    '''One.'''\n    return 1\n",
    ));
    let after = by_name(funcs(
        Lang::Python,
        "def f():\n    '''Two.'''\n    return 1\n",
    ));
    let d = diff_functions(
        &BTreeMap::from([("p".to_string(), before)]),
        &BTreeMap::from([("p".to_string(), after)]),
    );
    assert_eq!(d.changed.len(), 1);
    assert!(d.changed[0].docs_only);
}

#[test]
fn python_comments_do_not_change_a_function_at_all() {
    let a = one(Lang::Python, "def f():\n    return 1\n");
    let b = one(
        Lang::Python,
        "def f():\n    # note\n    return 1  # trailing\n",
    );
    assert_eq!(a.full_hash, b.full_hash);
}

#[test]
fn a_syntax_error_is_refused_with_its_line() {
    let e = extract_functions(Lang::Python, "def f(:\n    pass\n", "f").unwrap_err();
    assert!(
        matches!(e, ds_native::ast::AstError::Syntax { line: 1 }),
        "{e:?}"
    );
}

#[test]
fn a_file_nested_past_the_limit_is_refused() {
    let depth = 4000;
    let src = format!(
        "def f():\n    return {}1{}\n",
        "(".repeat(depth),
        ")".repeat(depth)
    );
    let r = extract_functions(Lang::Python, &src, "f");
    assert!(r.is_err(), "a {depth}-deep expression was analysed");
}

// ---- diff ---------------------------------------------------------------------------------------

#[test]
fn diff_reports_added_removed_changed_and_renamed() {
    let before = by_name(funcs(
        Lang::Python,
        "def keep(): return 1\ndef edit(): return 1\ndef gone(): return 5\ndef old(a):\n    t = a * 2\n    return t + 1\n",
    ));
    let after = by_name(funcs(
        Lang::Python,
        "def keep(): return 1\ndef edit(): return 2\ndef fresh(): return 9\ndef new(b):\n    u = b * 2\n    return u + 1\n",
    ));
    let d = diff_functions(
        &BTreeMap::from([("p".to_string(), before)]),
        &BTreeMap::from([("p".to_string(), after)]),
    );
    let q = |v: &[Function]| v.iter().map(|f| f.qualname.clone()).collect::<Vec<_>>();
    assert_eq!(q(&d.added), ["fresh"]);
    assert_eq!(q(&d.removed), ["gone"]);
    assert_eq!(d.changed.len(), 1);
    assert_eq!(d.changed[0].after.qualname, "edit");
    assert!(!d.changed[0].docs_only);
    assert_eq!(d.renamed.len(), 1);
    assert_eq!(
        (
            &d.renamed[0].before.qualname[..],
            &d.renamed[0].after.qualname[..]
        ),
        ("old", "new")
    );
}

// ---- JavaScript / TypeScript --------------------------------------------------------------------

#[test]
fn javascript_functions_methods_and_bound_arrows() {
    let fs = funcs(
        Lang::JavaScript,
        "function a(x) { return x; }\n\
         const b = (y, z = 2) => y + z;\n\
         let c = function () {};\n\
         class K {\n  m(p) { return p; }\n  static s() {}\n  field = () => 1;\n  get g() { return 1; }\n}\n\
         export function e() {}\n\
         export const f = async () => {};\n\
         export default function () {}\n\
         if (x) { function inner() {} }\n\
         function outer() { function hidden() {} }\n",
    );
    assert_eq!(
        names(&fs),
        ["a", "b", "c", "K.m", "K.s", "K.field", "K.g", "e", "f", "default", "inner", "outer"]
    );
    assert_eq!(fs[1].params, ["y", "z"]);
}

#[test]
fn typescript_ignores_types_and_renames_locals() {
    let a = one(
        Lang::TypeScript,
        "function sum(xs: number[], base: number): number {\n  let total = base;\n  for (const x of xs) { total += x; }\n  return total;\n}\n",
    );
    let b = one(
        Lang::TypeScript,
        "function add(items, start) {\n  let acc = start;\n  for (const it of items) { acc += it; }\n  return acc;\n}\n",
    );
    assert_eq!(a.fingerprint, b.fingerprint);
    assert_ne!(a.full_hash, b.full_hash);
}

#[test]
fn typescript_sameness_keeps_operations_and_properties() {
    let a = one(
        Lang::TypeScript,
        "function f(o: any) { return o.size + 1; }",
    );
    for other in [
        "function f(o: any) { return o.size - 1; }",
        "function f(o: any) { return o.length + 1; }",
        "function f(o: any) { return o.size + 2; }",
    ] {
        assert_ne!(
            a.fingerprint,
            one(Lang::TypeScript, other).fingerprint,
            "{other}"
        );
    }
}

#[test]
fn an_arrow_with_an_expression_body_equals_the_function_returning_it() {
    let a = one(Lang::JavaScript, "const f = (a) => a * 2;");
    let b = one(Lang::JavaScript, "function g(b) { return b * 2; }");
    assert_eq!(a.fingerprint, b.fingerprint);
}

#[test]
fn tsx_parses_jsx() {
    let f = one(
        Lang::Tsx,
        "export function View(p: {n: number}) { return <b>{p.n}</b>; }",
    );
    assert_eq!(f.qualname, "View");
}

// ---- Rust -------------------------------------------------------------------------------------------

#[test]
fn rust_functions_impls_traits_and_modules() {
    let fs = funcs(
        Lang::Rust,
        "fn a() {}\n\
         struct S;\n\
         impl S { pub fn new() -> S { S } fn m(&self, x: u32) -> u32 { x } }\n\
         impl<T> Tr for Wrapper<T> { fn m(&self) {} }\n\
         trait Tr { fn d(&self) {} fn sig(&self); }\n\
         mod inner { pub fn f() {} mod deeper { fn g() {} } }\n\
         fn outer() { fn hidden() {} }\n",
    );
    assert_eq!(
        names(&fs),
        [
            "a",
            "S.new",
            "S.m",
            "Wrapper.m",
            "Tr.d",
            "inner.f",
            "inner.deeper.g",
            "outer"
        ]
    );
    assert_eq!(fs[2].params, ["x"]);
}

#[test]
fn rust_sameness_renames_locals_and_keeps_types_and_calls() {
    let a = one(
        Lang::Rust,
        "fn f(items: &[u32], limit: u32) -> Vec<u32> {\n    let mut out = Vec::new();\n    for it in items { if *it > limit { out.push(*it); } }\n    out\n}\n",
    );
    let b = one(
        Lang::Rust,
        "pub fn g(xs: &[u32], cap: u32) -> Vec<u32> {\n    // changed names only\n    let mut res = Vec::new();\n    for x in xs { if *x > cap { res.push(*x); } }\n    res\n}\n",
    );
    assert_eq!(a.fingerprint, b.fingerprint);
    let c = one(
        Lang::Rust,
        "fn f(items: &[u64], limit: u64) -> Vec<u64> {\n    let mut out = Vec::new();\n    for it in items { if *it > limit { out.push(*it); } }\n    out\n}\n",
    );
    assert_ne!(a.fingerprint, c.fingerprint);
}

#[test]
fn rust_doc_comments_are_not_code() {
    let a = one(Lang::Rust, "fn f() -> u8 { 1 }");
    let b = one(
        Lang::Rust,
        "/// Returns one.\nfn f() -> u8 { 1 } // trailing\n",
    );
    assert_eq!(a.full_hash, b.full_hash);
}

#[test]
fn language_by_extension() {
    for (p, l) in [
        ("a.py", Some(Lang::Python)),
        ("a.mjs", Some(Lang::JavaScript)),
        ("a.ts", Some(Lang::TypeScript)),
        ("a.tsx", Some(Lang::Tsx)),
        ("a.rs", Some(Lang::Rust)),
        ("a.md", None),
        ("Makefile", None),
    ] {
        assert_eq!(Lang::from_path(p), l, "{p}");
    }
}

// ---- the pairs pyfunctions was asked about -----------------------------------------------------------

fn first(lang: Lang, src: &str) -> Function {
    funcs(lang, src).remove(0)
}

/// Each pair was run through `pyfunctions.extract_functions`; `same` is what it said.
#[test]
fn python_pairs_agree_with_pyfunctions() {
    let pairs: [(&str, &str, &str, bool); 20] = [
        (
            "a keyword name that is also a local",
            "def f(key):\n    return call(key=key)\n",
            "def f(other):\n    return call(key=other)\n",
            true,
        ),
        (
            "an f-string is not a docstring",
            "def f():\n    f'abc'\n    return 1\n",
            "def f():\n    return 1\n",
            false,
        ),
        (
            "bytes are not a docstring",
            "def f():\n    b'abc'\n    return 1\n",
            "def f():\n    return 1\n",
            false,
        ),
        (
            "a plain docstring is dropped",
            "def f():\n    'abc'\n    return 1\n",
            "def f():\n    return 1\n",
            true,
        ),
        (
            "joined strings are one docstring",
            "def f():\n    'a' 'b'\n    return 1\n",
            "def f():\n    return 1\n",
            true,
        ),
        (
            "a dotted import binds its first name",
            "def f():\n    import a.b\n    return a\n",
            "def g():\n    import a.b as z\n    return z\n",
            true,
        ),
        (
            "an annotated assignment is an assignment",
            "def f():\n    x: int = 1\n    return x\n",
            "def g():\n    y = 1\n    return y\n",
            true,
        ),
        (
            "a bare annotation is a pass",
            "def f():\n    x: int\n    return 1\n",
            "def f():\n    pass\n    return 1\n",
            true,
        ),
        (
            "a comprehension target is a local",
            "def f(xs):\n    return [x for x in xs]\n",
            "def f(ys):\n    return [y for y in ys]\n",
            true,
        ),
        (
            "a walrus target is a local",
            "def f(xs):\n    if (n := len(xs)) > 1:\n        return n\n",
            "def f(ys):\n    if (m := len(ys)) > 1:\n        return m\n",
            true,
        ),
        (
            "a nested def's name is a local",
            "def f():\n    def inner(): return 1\n    return inner()\n",
            "def f():\n    def other(): return 1\n    return other()\n",
            true,
        ),
        (
            "a deleted name is a local",
            "def f(x):\n    y = x\n    del y\n    return 1\n",
            "def f(x):\n    z = x\n    del z\n    return 1\n",
            true,
        ),
        (
            "a with target is a local",
            "def f(p):\n    with open(p) as fh:\n        return fh.read()\n",
            "def f(q):\n    with open(q) as g:\n        return g.read()\n",
            true,
        ),
        (
            "an except target is a local",
            "def f():\n    try:\n        pass\n    except E as err:\n        return err\n",
            "def f():\n    try:\n        pass\n    except E as boom:\n        return boom\n",
            true,
        ),
        (
            "a declared global keeps its name",
            "def f():\n    global G\n    G = 1\n",
            "def f():\n    global H\n    H = 1\n",
            false,
        ),
        (
            "tuple loop targets are locals",
            "def f(d):\n    for k, v in d.items():\n        pass\n    return k\n",
            "def f(d):\n    for a, b in d.items():\n        pass\n    return a\n",
            true,
        ),
        (
            "a lambda parameter is a local",
            "def f(xs):\n    return sorted(xs, key=lambda t: t[1])\n",
            "def f(ys):\n    return sorted(ys, key=lambda u: u[1])\n",
            true,
        ),
        (
            "a function's own name is a global in its body",
            "def f(n):\n    return f(n - 1)\n",
            "def g(n):\n    return g(n - 1)\n",
            false,
        ),
        (
            "a name bound only by del is a local",
            "def f():\n    del a\n    return 1\n",
            "def f():\n    del b\n    return 1\n",
            true,
        ),
        (
            "an augmented target is a local",
            "def f(a):\n    t = 0\n    t += a\n    return t\n",
            "def f(a):\n    s = 0\n    s += a\n    return s\n",
            true,
        ),
    ];
    for (what, a, b, same) in pairs {
        let (x, y) = (first(Lang::Python, a), first(Lang::Python, b));
        assert_eq!(x.fingerprint == y.fingerprint, same, "{what}");
    }
}

#[test]
fn javascript_catch_loop_and_destructuring_names_are_locals() {
    let pairs = [
        (
            "function f(){ try { g(); } catch (e) { return e; } }",
            "function f(){ try { g(); } catch (err) { return err; } }",
        ),
        (
            "function f(xs){ for (const x of xs) { h(x); } }",
            "function f(ys){ for (const y of ys) { h(y); } }",
        ),
        (
            "function f({k: a, b: [c]}, ...rest){ return a + c + rest.length; }",
            "function f({k: p, b: [q]}, ...others){ return p + q + others.length; }",
        ),
        (
            "function f(){ function inner(){ return 1; } return inner(); }",
            "function f(){ function other(){ return 1; } return other(); }",
        ),
    ];
    for (a, b) in pairs {
        assert_eq!(
            first(Lang::JavaScript, a).fingerprint,
            first(Lang::JavaScript, b).fingerprint,
            "{a}"
        );
    }
}

#[test]
fn rust_closure_match_and_if_let_names_are_locals() {
    let pairs = [
        (
            "fn f(v: Vec<u32>) -> Vec<u32> { v.into_iter().map(|a| a + 1).collect() }",
            "fn f(w: Vec<u32>) -> Vec<u32> { w.into_iter().map(|b| b + 1).collect() }",
        ),
        (
            "fn f(o: Option<u32>) -> u32 { match o { Some(n) => n, None => 0 } }",
            "fn f(p: Option<u32>) -> u32 { match p { Some(m) => m, None => 0 } }",
        ),
        (
            "fn f(o: Option<u32>) -> u32 { if let Some(n) = o { n } else { 0 } }",
            "fn f(p: Option<u32>) -> u32 { if let Some(m) = p { m } else { 0 } }",
        ),
    ];
    for (a, b) in pairs {
        assert_eq!(
            first(Lang::Rust, a).fingerprint,
            first(Lang::Rust, b).fingerprint,
            "{a}"
        );
    }
    // A constant is not a binding: a different constant is a different function.
    assert_ne!(
        first(
            Lang::Rust,
            "fn f(o: u8) -> u8 { match o { A => 1, _ => 2 } }"
        )
        .fingerprint,
        first(
            Lang::Rust,
            "fn f(o: u8) -> u8 { match o { B => 1, _ => 2 } }"
        )
        .fingerprint
    );
    // `None` is a variant, not a binding: a different variant is a different function.
    assert_ne!(
        first(
            Lang::Rust,
            "fn f(o: Option<u32>) -> u32 { match o { Some(n) => n, None => 0 } }"
        )
        .fingerprint,
        first(
            Lang::Rust,
            "fn f(o: Option<u32>) -> u32 { match o { Some(n) => n, _ => 0 } }"
        )
        .fingerprint
    );
}

#[test]
fn similarity_is_symmetric_bounded_and_ranks_by_shared_structure() {
    let base = first(
        Lang::Python,
        "def f(xs):\n    out = []\n    for x in xs:\n        if x:\n            out.append(x)\n    return out\n",
    );
    let more = first(
        Lang::Python,
        "def f(xs):\n    out = []\n    for x in xs:\n        if x:\n            out.append(x)\n        if x > 1:\n            out.append(x)\n    return out\n",
    );
    let other = first(
        Lang::Python,
        "def f(a, b):\n    return {a: b, 'k': [a, b]}\n",
    );
    assert_eq!(similarity(&base, &base), 1.0);
    assert_eq!(similarity(&base, &more), similarity(&more, &base));
    let near = similarity(&base, &more);
    let far = similarity(&base, &other);
    assert!(0.4 < near && near < 1.0, "{near}");
    assert!(far < near, "{far} vs {near}");
    // Runs of three node kinds.
    assert!(base.grams.keys().all(|k| k.split('|').count() == 3));
    assert_eq!(base.grams.values().sum::<u32>() as usize, base.nodes - 2);
}

#[test]
fn a_destructured_property_name_is_not_a_local() {
    // `{a}` reads property `a`; renaming the variable would read another property.
    assert_ne!(
        first(Lang::JavaScript, "function f({a}) { return a; }").fingerprint,
        first(Lang::JavaScript, "function f({p}) { return p; }").fingerprint
    );
}

// ---- the names a function calls -----------------------------------------------------------------

fn calls(lang: Lang, src: &str) -> Vec<String> {
    first(lang, src).calls
}

#[test]
fn python_calls_are_the_last_segment_of_each_callee() {
    let src = "@deco(1)\ndef f(x):\n    a.b.c(x)\n    plain(1)\n    plain(2)\n    (lambda: 0)()\n    xs[0]()\n    return Klass(x).method()\n";
    // The two calls through a subscript and a lambda have no name; `deco` is called at definition.
    assert_eq!(
        calls(Lang::Python, src),
        ["Klass", "c", "deco", "method", "plain"]
    );
    assert_eq!(
        calls(Lang::Python, "def f():\n    return 1\n"),
        Vec::<String>::new()
    );
}

#[test]
fn a_function_nested_in_another_contributes_its_calls_to_the_outer_one() {
    let src = "def outer():\n    def inner():\n        deep()\n    inner()\n";
    assert_eq!(calls(Lang::Python, src), ["deep", "inner"]);
}

#[test]
fn javascript_and_typescript_calls() {
    let js = "function f(o) { o.a.b(1); g(); new Thing(); (0, h)(); o[k](); }\n";
    assert_eq!(calls(Lang::JavaScript, js), ["Thing", "b", "g"]);
    let ts = "function f<T>(o: T) { return o.run<number>(1) + helper(); }\n";
    assert_eq!(calls(Lang::TypeScript, ts), ["helper", "run"]);
    let tsx = "function F() { return <div onClick={() => go()}>{render()}</div>; }\n";
    assert_eq!(calls(Lang::Tsx, tsx), ["go", "render"]);
}

#[test]
fn rust_calls_include_paths_methods_and_generic_calls_but_not_macros() {
    let src =
        "fn f() { a::b::c(); x.y.z(); plain(); parse::<u8>(); println!(\"{}\", skipped()); }\n";
    // A macro's arguments are tokens, not call expressions, so `skipped` is not seen.
    assert_eq!(calls(Lang::Rust, src), ["c", "parse", "plain", "z"]);
}
