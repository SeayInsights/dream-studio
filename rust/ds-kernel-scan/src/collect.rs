//! The walk over one parsed file: it builds the scopes of the crate, records every name written
//! (a path, a `use` leaf, a glob, a macro call) with the scope it stands in, and refuses what the
//! scan cannot read. Resolving the names happens afterwards, in `lib.rs`, once every file has
//! been walked.

use proc_macro2::{TokenStream, TokenTree};
use syn::ext::IdentExt;
use syn::visit::{self, Visit};
use syn::{
    Arm, Attribute, Block, Expr, ExprUnsafe, Field, FieldPat, FieldValue, FnArg, GenericParam,
    ImplItem, Item, ItemExternCrate, ItemForeignMod, ItemImpl, ItemMod, ItemTrait, ItemUse, Macro,
    Meta, Pat, Path, Signature, Stmt, TraitItem, Type, TypeBareFn, TypeParamBound, UseTree,
    Variant,
};

use crate::cfg;
use crate::model::{Scope, ScopeId, Target};
use crate::{FileId, Occ, OccKind, State};

/// What an attribute may not be: each names code or a symbol the scan cannot read.
const REFUSED_ATTRIBUTES: [(&str, &str); 7] = [
    ("path", "takes source from elsewhere with #[path] or include! (also behind cfg_attr), which the scan cannot follow"),
    ("macro_use", "has #[macro_use], which brings in macros the scan cannot name"),
    ("macro_export", "has #[macro_export], which publishes a macro the scan cannot read"),
    ("no_mangle", "has #[no_mangle], which defines a symbol the linker resolves by name"),
    ("export_name", "has #[export_name], which defines a symbol the linker resolves by name"),
    ("link_section", "has #[link_section], which places code where the scan cannot see it"),
    ("link", "has #[link], which names a native library the scan cannot read"),
];

macro_rules! attrs_of {
    ($value:expr, $enum:ident :: { $($variant:ident),+ $(,)? }) => {
        match $value {
            $($enum::$variant(inner) => Some(&inner.attrs[..]),)+
            _ => None,
        }
    };
}

fn item_attrs(item: &Item) -> Option<&[Attribute]> {
    attrs_of!(item, Item::{
        Const, Enum, ExternCrate, Fn, ForeignMod, Impl, Macro, Mod, Static, Struct, Trait,
        TraitAlias, Type, Union, Use
    })
}

fn expr_attrs(expr: &Expr) -> Option<&[Attribute]> {
    attrs_of!(expr, Expr::{
        Array, Assign, Async, Await, Binary, Block, Break, Call, Cast, Closure, Const, Continue,
        Field, ForLoop, Group, If, Index, Infer, Let, Lit, Loop, Macro, Match, MethodCall, Paren,
        Path, Range, RawAddr, Reference, Repeat, Return, Struct, Try, TryBlock, Tuple, Unary,
        Unsafe, While, Yield
    })
}

fn pat_attrs(pat: &Pat) -> Option<&[Attribute]> {
    attrs_of!(pat, Pat::{
        Const, Ident, Lit, Macro, Or, Paren, Path, Range, Reference, Rest, Slice, Struct, Tuple,
        TupleStruct, Type, Wild
    })
}

fn segments(path: &Path) -> Vec<String> {
    let mut segs: Vec<String> = Vec::new();
    if path.leading_colon.is_some() {
        segs.push("::".to_string());
    }
    segs.extend(path.segments.iter().map(|s| s.ident.unraw().to_string()));
    segs
}

/// The leaves of a `use` tree: the full path, the name it binds (none for a glob or `as _`) and
/// whether it is a glob.
struct Leaf {
    path: Vec<String>,
    name: Option<String>,
    glob: bool,
}

fn flatten(tree: &UseTree, prefix: &[String], out: &mut Vec<Leaf>) {
    match tree {
        UseTree::Path(p) => {
            let mut next = prefix.to_vec();
            next.push(p.ident.unraw().to_string());
            flatten(&p.tree, &next, out);
        }
        UseTree::Name(n) => {
            let ident = n.ident.unraw().to_string();
            if ident == "self" && !prefix.is_empty() {
                out.push(Leaf {
                    path: prefix.to_vec(),
                    name: prefix.last().cloned(),
                    glob: false,
                });
            } else {
                let mut path = prefix.to_vec();
                path.push(ident.clone());
                out.push(Leaf {
                    path,
                    name: Some(ident),
                    glob: false,
                });
            }
        }
        UseTree::Rename(r) => {
            let ident = r.ident.unraw().to_string();
            let mut path = prefix.to_vec();
            if !(ident == "self" && !prefix.is_empty()) {
                path.push(ident);
            }
            let name = r.rename.unraw().to_string();
            out.push(Leaf {
                path,
                name: (name != "_").then_some(name),
                glob: false,
            });
        }
        UseTree::Glob(_) => out.push(Leaf {
            path: prefix.to_vec(),
            name: None,
            glob: true,
        }),
        UseTree::Group(g) => {
            for item in &g.items {
                flatten(item, prefix, out);
            }
        }
    }
}

/// The most (module file, declaring scope) pairs one crate may have: far beyond any real crate, so
/// reaching it is a refusal and not a limit anyone meets.
const MODULE_LIMIT: usize = 10_000;

pub struct Collector<'s> {
    pub st: &'s mut State,
    pub file: FileId,
    pub scope: ScopeId,
    /// The directory the files of `mod x;` declared in the current module are looked up in.
    pub dir: String,
}

impl Collector<'_> {
    pub fn refuse(&mut self, message: impl Into<String>) {
        self.st.reports[self.file].refusals.insert(message.into());
    }

    fn occ(&mut self, segs: Vec<String>, kind: OccKind) {
        self.st.occs.push(Occ {
            file: self.file,
            scope: self.scope,
            segs,
            kind,
        });
    }

    fn unsafe_used(&mut self) {
        self.st.reports[self.file].capabilities.insert("unsafe");
    }

    fn removed(&self, attrs: &[Attribute]) -> bool {
        cfg::removed(attrs, self.st.test_builtin)
    }

    /// The attributes of a node that is compiled: what they refuse, and the code they carry.
    pub fn attributes(&mut self, attrs: &[Attribute]) {
        for meta in cfg::expanded(attrs) {
            self.meta(&meta);
        }
    }

    fn meta(&mut self, meta: &Meta) {
        let path = meta.path();
        self.occ(segments(path), OccKind::Path);
        if let Some(name) = path.get_ident().map(|i| i.unraw().to_string()) {
            if let Some((_, why)) = REFUSED_ATTRIBUTES.iter().find(|(n, _)| *n == name) {
                self.refuse(*why);
            }
        }
        match meta {
            Meta::Path(_) => {}
            Meta::NameValue(nv) => self.visit_expr(&nv.value),
            Meta::List(list) => {
                if list.path.is_ident("unsafe") {
                    self.unsafe_used();
                    if let Some(inner) = cfg::meta_list(&list.tokens) {
                        for m in inner {
                            self.meta(&m);
                        }
                        return;
                    }
                }
                self.tokens(&list.tokens);
            }
        }
    }

    /// The names written in tokens the parser does not read (a helper attribute's arguments, such
    /// as `#[error("..", path::to())]`): every path in them is recorded, and a macro call in them
    /// is a macro call. A path is a run of identifiers joined by `::`; after a `.` it is a
    /// method or field name and is not one.
    pub fn tokens(&mut self, stream: &TokenStream) {
        let toks: Vec<TokenTree> = stream.clone().into_iter().collect();
        let mut i = 0;
        while i < toks.len() {
            match &toks[i] {
                TokenTree::Group(g) => {
                    self.tokens(&g.stream());
                    i += 1;
                }
                TokenTree::Punct(p) if p.as_char() == ':' && is_colon(&toks, i + 1) => {
                    // A leading `::` (`::std::fs::read`): the path that follows starts at a crate.
                    if let Some(TokenTree::Ident(_)) = toks.get(i + 2) {
                        let (segs, next) = path_at(&toks, i + 2, vec!["::".to_string()]);
                        self.path_or_macro(&toks, segs, next);
                        i = next;
                    } else {
                        i += 2;
                    }
                }
                TokenTree::Ident(word) => {
                    // The tokens are not parsed, so `unsafe { .. }` in an argument of a helper
                    // attribute is not seen as a block: the word alone is enough to count.
                    if word == "unsafe" {
                        self.unsafe_used();
                    }
                    let after_dot =
                        i > 0 && matches!(&toks[i - 1], TokenTree::Punct(p) if p.as_char() == '.');
                    let (segs, next) = path_at(&toks, i, Vec::new());
                    if after_dot {
                        i = next;
                        continue;
                    }
                    self.path_or_macro(&toks, segs, next);
                    i = next;
                }
                _ => i += 1,
            }
        }
    }

    fn path_or_macro(&mut self, toks: &[TokenTree], segs: Vec<String>, next: usize) {
        if let (Some(TokenTree::Punct(bang)), Some(TokenTree::Group(group))) =
            (toks.get(next), toks.get(next + 1))
        {
            if bang.as_char() == '!' {
                self.occ(segs, OccKind::Macro(group.stream()));
                // The macro reads its own arguments; skip the group the caller would scan.
                return;
            }
        }
        self.occ(segs, OccKind::Path);
    }

    fn new_scope(&mut self, parent: Option<ScopeId>, module: bool) -> ScopeId {
        let current = &self.st.model.scopes[self.scope];
        let scope = Scope {
            parent,
            module: current.module,
            root: current.root,
            mod_parent: if module { Some(current.module) } else { None },
            ..Scope::default()
        };
        let id = self.st.model.add_scope(scope);
        if module {
            self.st.model.scopes[id].module = id;
        }
        id
    }

    fn module_files(&mut self, name: &str) {
        let join = |tail: &str| {
            if self.dir.is_empty() {
                tail.to_string()
            } else {
                format!("{}/{}", self.dir, tail)
            }
        };
        let candidates = [join(&format!("{name}.rs")), join(&format!("{name}/mod.rs"))];
        let child_dir = join(name);
        let mut found = false;
        for candidate in &candidates {
            let Some(&file) = self.st.index.get(candidate) else {
                continue;
            };
            found = true;
            // The file is a module of the scope that declares it, and a module of its own for each
            // scope that does: the two `mod a`s of `#[cfg(p)] mod a {..} #[cfg(not(p))] mod a {..}`
            // or of a crate's two roots each have a `b.rs` that sees its own `super::` and
            // `crate::`.
            let key = (file, self.scope);
            let scope = match self.st.file_scope.get(&key) {
                Some(&scope) => scope,
                None if self.st.file_scope.len() >= MODULE_LIMIT => {
                    self.refuse(format!(
                        "has more than {MODULE_LIMIT} module files (a file counts once for each module that declares it), more than the scan reads"
                    ));
                    continue;
                }
                None => {
                    let scope = self.new_scope(None, true);
                    self.st.file_scope.insert(key, scope);
                    self.st.pending.push((file, scope, child_dir.clone()));
                    scope
                }
            };
            let here = self.scope;
            self.st
                .model
                .bind(here, name.to_string(), Target::Module(scope));
        }
        if !found {
            self.refuse(format!(
                "declares `mod {name};` but no file for it is among those scanned (looked for {} and {})",
                candidates[0], candidates[1]
            ));
        }
    }
}

fn is_colon(toks: &[TokenTree], at: usize) -> bool {
    matches!(toks.get(at), Some(TokenTree::Punct(p)) if p.as_char() == ':')
}

/// The path that starts at the identifier `toks[at]`: its segments and the index after it.
fn path_at(toks: &[TokenTree], at: usize, mut segs: Vec<String>) -> (Vec<String>, usize) {
    let mut i = at;
    while let Some(TokenTree::Ident(id)) = toks.get(i) {
        segs.push(id.unraw().to_string());
        i += 1;
        if is_colon(toks, i)
            && is_colon(toks, i + 1)
            && matches!(toks.get(i + 2), Some(TokenTree::Ident(_)))
        {
            i += 2;
        } else {
            break;
        }
    }
    (segs, i)
}

impl<'ast> Visit<'ast> for Collector<'_> {
    fn visit_item(&mut self, item: &'ast Item) {
        if let Item::Verbatim(tokens) = item {
            self.refuse(format!(
                "has an item the parser does not represent (`{tokens}`)"
            ));
            return;
        }
        if let Some(attrs) = item_attrs(item) {
            if self.removed(attrs) {
                return;
            }
            self.attributes(attrs);
        }
        visit::visit_item(self, item);
    }

    fn visit_impl_item(&mut self, item: &'ast ImplItem) {
        let attrs = match item {
            ImplItem::Const(i) => &i.attrs[..],
            ImplItem::Fn(i) => &i.attrs[..],
            ImplItem::Type(i) => &i.attrs[..],
            ImplItem::Macro(i) => &i.attrs[..],
            ImplItem::Verbatim(tokens) => {
                self.refuse(format!(
                    "has an impl item the parser does not represent (`{tokens}`)"
                ));
                return;
            }
            _ => &[],
        };
        if self.removed(attrs) {
            return;
        }
        self.attributes(attrs);
        visit::visit_impl_item(self, item);
    }

    fn visit_trait_item(&mut self, item: &'ast TraitItem) {
        let attrs = match item {
            TraitItem::Const(i) => &i.attrs[..],
            TraitItem::Fn(i) => &i.attrs[..],
            TraitItem::Type(i) => &i.attrs[..],
            TraitItem::Macro(i) => &i.attrs[..],
            TraitItem::Verbatim(tokens) => {
                self.refuse(format!(
                    "has a trait item the parser does not represent (`{tokens}`)"
                ));
                return;
            }
            _ => &[],
        };
        if self.removed(attrs) {
            return;
        }
        self.attributes(attrs);
        visit::visit_trait_item(self, item);
    }

    fn visit_stmt(&mut self, stmt: &'ast Stmt) {
        let attrs = match stmt {
            Stmt::Local(local) => &local.attrs[..],
            Stmt::Macro(mac) => &mac.attrs[..],
            _ => &[],
        };
        if self.removed(attrs) {
            return;
        }
        self.attributes(attrs);
        visit::visit_stmt(self, stmt);
    }

    fn visit_expr(&mut self, expr: &'ast Expr) {
        if let Expr::Verbatim(tokens) = expr {
            self.refuse(format!(
                "has an expression the parser does not represent (`{tokens}`)"
            ));
            return;
        }
        if let Some(attrs) = expr_attrs(expr) {
            if self.removed(attrs) {
                return;
            }
            self.attributes(attrs);
        }
        visit::visit_expr(self, expr);
    }

    fn visit_pat(&mut self, pat: &'ast Pat) {
        if let Pat::Verbatim(tokens) = pat {
            self.refuse(format!(
                "has a pattern the parser does not represent (`{tokens}`)"
            ));
            return;
        }
        if let Some(attrs) = pat_attrs(pat) {
            self.attributes(attrs);
        }
        visit::visit_pat(self, pat);
    }

    fn visit_type(&mut self, ty: &'ast Type) {
        if let Type::Verbatim(tokens) = ty {
            self.refuse(format!(
                "has a type the parser does not represent (`{tokens}`)"
            ));
            return;
        }
        visit::visit_type(self, ty);
    }

    fn visit_type_param_bound(&mut self, bound: &'ast TypeParamBound) {
        if let TypeParamBound::Verbatim(tokens) = bound {
            self.refuse(format!(
                "has a bound the parser does not represent (`{tokens}`)"
            ));
            return;
        }
        visit::visit_type_param_bound(self, bound);
    }

    fn visit_arm(&mut self, arm: &'ast Arm) {
        if self.removed(&arm.attrs) {
            return;
        }
        self.attributes(&arm.attrs);
        visit::visit_arm(self, arm);
    }

    fn visit_field(&mut self, field: &'ast Field) {
        if self.removed(&field.attrs) {
            return;
        }
        self.attributes(&field.attrs);
        visit::visit_field(self, field);
    }

    fn visit_variant(&mut self, variant: &'ast Variant) {
        if self.removed(&variant.attrs) {
            return;
        }
        self.attributes(&variant.attrs);
        visit::visit_variant(self, variant);
    }

    fn visit_field_value(&mut self, field: &'ast FieldValue) {
        if self.removed(&field.attrs) {
            return;
        }
        self.attributes(&field.attrs);
        visit::visit_field_value(self, field);
    }

    fn visit_field_pat(&mut self, field: &'ast FieldPat) {
        if self.removed(&field.attrs) {
            return;
        }
        self.attributes(&field.attrs);
        visit::visit_field_pat(self, field);
    }

    fn visit_fn_arg(&mut self, arg: &'ast FnArg) {
        let attrs = match arg {
            FnArg::Receiver(r) => &r.attrs[..],
            FnArg::Typed(t) => &t.attrs[..],
        };
        if self.removed(attrs) {
            return;
        }
        self.attributes(attrs);
        visit::visit_fn_arg(self, arg);
    }

    fn visit_generic_param(&mut self, param: &'ast GenericParam) {
        let attrs = match param {
            GenericParam::Lifetime(p) => &p.attrs[..],
            GenericParam::Type(p) => &p.attrs[..],
            GenericParam::Const(p) => &p.attrs[..],
        };
        if self.removed(attrs) {
            return;
        }
        self.attributes(attrs);
        visit::visit_generic_param(self, param);
    }

    fn visit_bare_fn_arg(&mut self, arg: &'ast syn::BareFnArg) {
        if self.removed(&arg.attrs) {
            return;
        }
        self.attributes(&arg.attrs);
        visit::visit_bare_fn_arg(self, arg);
    }

    fn visit_path(&mut self, path: &'ast Path) {
        self.occ(segments(path), OccKind::Path);
        visit::visit_path(self, path);
    }

    fn visit_macro(&mut self, mac: &'ast Macro) {
        let segs = segments(&mac.path);
        if segs == ["macro_rules"] {
            self.refuse(
                "defines a macro with `macro_rules!`, which expands to code the scan does not read",
            );
            return;
        }
        self.occ(segs, OccKind::Macro(mac.tokens.clone()));
    }

    fn visit_block(&mut self, block: &'ast Block) {
        if !block.stmts.iter().any(|s| matches!(s, Stmt::Item(_))) {
            visit::visit_block(self, block);
            return;
        }
        let outer = self.scope;
        let scope = self.new_scope(Some(outer), false);
        self.scope = scope;
        visit::visit_block(self, block);
        self.scope = outer;
    }

    fn visit_item_use(&mut self, item: &'ast ItemUse) {
        let mut leaves = Vec::new();
        let prefix = if item.leading_colon.is_some() {
            vec!["::".to_string()]
        } else {
            Vec::new()
        };
        flatten(&item.tree, &prefix, &mut leaves);
        let scope = self.scope;
        for leaf in leaves {
            if leaf.glob {
                self.st.model.scopes[scope].globs.push(leaf.path.clone());
                self.occ(leaf.path, OccKind::Glob);
            } else {
                if let Some(name) = leaf.name {
                    self.st
                        .model
                        .bind(scope, name, Target::Path(leaf.path.clone()));
                }
                self.occ(leaf.path, OccKind::Use);
            }
        }
    }

    fn visit_item_extern_crate(&mut self, item: &'ast ItemExternCrate) {
        let ident = item.ident.unraw().to_string();
        let name = item
            .rename
            .as_ref()
            .map(|(_, n)| n.unraw().to_string())
            .unwrap_or_else(|| ident.clone());
        let scope = self.scope;
        // An `extern crate` item at the crate root also adds its name to the extern prelude, so
        // every module of the crate can use it; anywhere else it is bound where it stands.
        let at_root = self.st.model.scopes[scope].root == scope;
        if ident == "self" {
            let root = self.st.model.scopes[scope].root;
            if at_root {
                self.st
                    .model
                    .bind_prelude(scope, name.clone(), Target::Module(root));
            }
            self.st.model.bind(scope, name, Target::Module(root));
            return;
        }
        let real = self
            .st
            .model
            .externs
            .get(&ident)
            .cloned()
            .unwrap_or_else(|| ident.clone());
        if at_root {
            self.st
                .model
                .bind_prelude(scope, name.clone(), Target::Extern(real.clone()));
        }
        self.st.model.bind(scope, name, Target::Extern(real));
        self.occ(vec![ident], OccKind::Use);
    }

    fn visit_item_mod(&mut self, item: &'ast ItemMod) {
        let name = item.ident.unraw().to_string();
        match &item.content {
            None => {
                // A module redirected with #[path] is refused already; its file is not looked for.
                let redirected = cfg::expanded(&item.attrs)
                    .iter()
                    .any(|m| matches!(m, Meta::NameValue(nv) if nv.path.is_ident("path")));
                if !redirected {
                    self.module_files(&name);
                }
            }
            Some((_, items)) => {
                let outer = self.scope;
                let scope = self.new_scope(None, true);
                self.st
                    .model
                    .bind(outer, name.clone(), Target::Module(scope));
                let inner_dir = if self.dir.is_empty() {
                    name
                } else {
                    format!("{}/{}", self.dir, name)
                };
                let outer_dir = std::mem::replace(&mut self.dir, inner_dir);
                self.scope = scope;
                for inner in items {
                    self.visit_item(inner);
                }
                self.scope = outer;
                self.dir = outer_dir;
            }
        }
    }

    fn visit_item_foreign_mod(&mut self, item: &'ast ItemForeignMod) {
        self.refuse("has an `extern` block, which declares foreign functions the scan cannot name");
        if item.unsafety.is_some() {
            self.unsafe_used();
        }
        visit::visit_item_foreign_mod(self, item);
    }

    fn visit_item_impl(&mut self, item: &'ast ItemImpl) {
        if item.unsafety.is_some() {
            self.unsafe_used();
        }
        visit::visit_item_impl(self, item);
    }

    fn visit_item_trait(&mut self, item: &'ast ItemTrait) {
        if item.unsafety.is_some() {
            self.unsafe_used();
        }
        visit::visit_item_trait(self, item);
    }

    fn visit_signature(&mut self, sig: &'ast Signature) {
        if sig.unsafety.is_some() {
            self.unsafe_used();
        }
        visit::visit_signature(self, sig);
    }

    fn visit_expr_unsafe(&mut self, expr: &'ast ExprUnsafe) {
        self.unsafe_used();
        visit::visit_expr_unsafe(self, expr);
    }

    fn visit_type_bare_fn(&mut self, ty: &'ast TypeBareFn) {
        if ty.unsafety.is_some() {
            self.unsafe_used();
        }
        visit::visit_type_bare_fn(self, ty);
    }
}
