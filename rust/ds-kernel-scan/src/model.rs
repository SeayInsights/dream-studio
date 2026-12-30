//! Names: the scopes of a crate (its modules and the blocks that hold items), what each one binds,
//! and the resolution of a path to the external items it may stand for.
//!
//! A path is resolved the way rustc resolves it, minus what is not needed to answer "does this
//! name something outside the crate": a name is looked up in the block scopes around it up to its
//! module (a module does not see its parent's names), `crate`, `self` and `super` walk the module
//! tree (across files), `use` bindings and `extern crate` items are followed to the end of any chain,
//! and a glob import supplies every name its prefix has. Where rustc picks one candidate this
//! takes all of them: a local item named like an import is read as the import as well, and a glob
//! is asked a name even when an item or an import binds it (the two may live in different
//! namespaces). That is meant to cost a false alarm at worst and never a path read as fewer than
//! it can mean. Nothing proves it: only the cases of the planted table (`tests/planted.txt`) hold
//! the scan to it, and an `extern crate` alias at the crate root, which every module of the crate
//! sees, was once missed. The scan does not model rustc's namespaces, so it cannot say which
//! one a name is in, and it does not need to: every meaning it can find is followed.
//!
//! An external path comes out as `[root, segments..]`, `root` being the real name of the crate
//! (a dependency renamed in `Cargo.toml` is mapped back). A path that stays inside the crate
//! comes out as nothing: the code it names is scanned where it is written.

use std::collections::{BTreeSet, HashMap, HashSet};

use crate::tables::{FFI_CRATES, SYSTEM_CRATES};

pub type ScopeId = usize;

#[derive(Clone, Debug)]
pub enum Target {
    /// A path as written in the scope that declares the binding (`use a::b as c` binds `c` to
    /// `[a, b]`).
    Path(Vec<String>),
    /// A module of the crate, declared in this scope.
    Module(ScopeId),
    /// A crate: `extern crate libc as l;` binds `l` to `libc`.
    Extern(String),
}

#[derive(Debug, Default)]
pub struct Scope {
    /// The block or module a block scope is inside, for the name lookup that walks outwards.
    /// A module has none: it sees only its own names.
    pub parent: Option<ScopeId>,
    /// The nearest module scope (itself, for a module): what `self` means.
    pub module: ScopeId,
    /// The root module of the crate this scope is in: what `crate` means.
    pub root: ScopeId,
    /// The module this module is in: what `super` means.
    pub mod_parent: Option<ScopeId>,
    pub names: HashMap<String, Vec<Target>>,
    pub globs: Vec<Vec<String>>,
    /// The crate names an `extern crate` item at the crate root adds to the extern prelude, which
    /// every module of the crate sees (`extern crate std as s;` lets any module write `s::fs`).
    /// Only a crate root has any.
    pub prelude: HashMap<String, Vec<Target>>,
}

#[derive(Debug, Default)]
pub struct Model {
    pub scopes: Vec<Scope>,
    /// The names a crate may be reached by besides `std`, `core`, `alloc`, `libc` and
    /// `windows_sys`: a dependency's name in the source, and the real crate it stands for.
    pub externs: HashMap<String, String>,
}

/// The most steps one resolution may take: far beyond any real file, so a cap is a refusal and not
/// a limit anyone meets.
const STEP_LIMIT: usize = 20_000;

/// The deepest a resolution may nest (each import followed, each `super::`): a chain of imports
/// that long would overflow the stack before the step limit, so it is a refusal too. Far beyond
/// any real file.
const DEPTH_LIMIT: usize = 200;

pub struct Resolution {
    pub paths: BTreeSet<Vec<String>>,
    /// The step limit was reached: the answer may be incomplete.
    pub exhausted: bool,
}

impl Model {
    pub fn add_scope(&mut self, scope: Scope) -> ScopeId {
        self.scopes.push(scope);
        self.scopes.len() - 1
    }

    pub fn bind(&mut self, scope: ScopeId, name: String, target: Target) {
        self.scopes[scope]
            .names
            .entry(name)
            .or_default()
            .push(target);
    }

    /// Add `name` to the extern prelude of the crate whose root module is `root`.
    pub fn bind_prelude(&mut self, root: ScopeId, name: String, target: Target) {
        self.scopes[root]
            .prelude
            .entry(name)
            .or_default()
            .push(target);
    }

    fn extern_root(&self, name: &str) -> Option<String> {
        if SYSTEM_CRATES.contains(&name) || FFI_CRATES.contains(&name) {
            return Some(name.to_string());
        }
        self.externs.get(name).cloned()
    }

    /// Every external path `segs`, written in `scope`, may stand for.
    pub fn resolve(&self, scope: ScopeId, segs: &[String]) -> Resolution {
        let mut walk = Walk {
            model: self,
            names: HashSet::new(),
            globs: HashSet::new(),
            out: BTreeSet::new(),
            steps: 0,
            depth: 0,
        };
        walk.path(scope, segs);
        Resolution {
            paths: walk.out,
            exhausted: walk.steps > STEP_LIMIT,
        }
    }
}

struct Walk<'a> {
    model: &'a Model,
    /// Bindings being followed: a name is not followed again inside its own expansion, so
    /// `use a as b; use b as a;` and `use x::y as x;` end.
    names: HashSet<(ScopeId, String)>,
    /// Globs being used to look a name up: a glob is not used to resolve its own prefix.
    globs: HashSet<(ScopeId, usize)>,
    out: BTreeSet<Vec<String>>,
    steps: usize,
    depth: usize,
}

fn join(head: &[String], tail: &[String]) -> Vec<String> {
    head.iter().chain(tail).cloned().collect()
}

impl Walk<'_> {
    /// Enter one level of nesting; false (and the limit reached, as a step limit is) when it is too deep.
    fn enter(&mut self) -> bool {
        self.steps += 1;
        if self.depth >= DEPTH_LIMIT {
            self.steps = STEP_LIMIT + 1;
        }
        if self.steps > STEP_LIMIT {
            return false;
        }
        self.depth += 1;
        true
    }

    fn path(&mut self, scope: ScopeId, segs: &[String]) {
        if self.enter() {
            self.path_inside(scope, segs);
            self.depth -= 1;
        }
    }

    fn path_inside(&mut self, scope: ScopeId, segs: &[String]) {
        let Some((head, rest)) = segs.split_first() else {
            return;
        };
        let model = self.model;
        let sc = &model.scopes[scope];
        match head.as_str() {
            "::" => {
                if let Some((first, tail)) = rest.split_first() {
                    if let Some(root) = self.model.extern_root(first) {
                        self.out.insert(join(&[root], tail));
                    }
                    self.prelude(sc.root, first, tail);
                }
            }
            "crate" => self.module_path(sc.root, rest),
            "self" => self.module_path(sc.module, rest),
            "super" => self.module_path(sc.module, segs),
            _ => {
                let mut cur = Some(scope);
                while let Some(s) = cur {
                    self.lookup(s, head, rest);
                    cur = self.model.scopes[s].parent;
                }
                if let Some(root) = self.model.extern_root(head) {
                    self.out.insert(join(&[root], rest));
                }
                self.prelude(sc.root, head, rest);
            }
        }
    }

    /// `head` (followed by `rest`) read as a name of the extern prelude of the crate whose root
    /// module is `root`: what an `extern crate` item at that root binds, seen from any module.
    fn prelude(&mut self, root: ScopeId, head: &str, rest: &[String]) {
        let model = self.model;
        let Some(targets) = model.scopes[root].prelude.get(head) else {
            return;
        };
        for target in targets {
            match target {
                Target::Extern(real) => {
                    self.out.insert(join(std::slice::from_ref(real), rest));
                }
                Target::Module(module) => self.module_path(*module, rest),
                Target::Path(_) => {}
            }
        }
    }

    /// `segs` resolved inside the module `module`: only that module's own names, the way a path
    /// written after `crate::`, `self::` or `super::` is read.
    fn module_path(&mut self, module: ScopeId, segs: &[String]) {
        if self.enter() {
            self.module_path_inside(module, segs);
            self.depth -= 1;
        }
    }

    fn module_path_inside(&mut self, module: ScopeId, segs: &[String]) {
        let Some((head, rest)) = segs.split_first() else {
            return;
        };
        match head.as_str() {
            "super" => {
                if let Some(parent) = self.model.scopes[module].mod_parent {
                    self.module_path(parent, rest);
                }
            }
            _ => self.lookup(module, head, rest),
        }
    }

    /// What `head` (followed by `rest`) names through the bindings and globs of one scope.
    fn lookup(&mut self, scope: ScopeId, head: &str, rest: &[String]) {
        let model = self.model;
        let sc = &model.scopes[scope];
        if let Some(targets) = sc.names.get(head) {
            let key = (scope, head.to_string());
            if self.names.insert(key.clone()) {
                for target in targets {
                    match target {
                        Target::Path(path) => {
                            let full = join(path, rest);
                            self.path(scope, &full);
                        }
                        Target::Module(module) => self.module_path(*module, rest),
                        Target::Extern(root) => {
                            self.out.insert(join(std::slice::from_ref(root), rest));
                        }
                    }
                }
                self.names.remove(&key);
            }
        }
        // A name an item or an import binds does not hide what a glob supplies: rustc keeps a
        // separate namespace for types and modules, values and macros, and an import of a
        // function named `process` leaves `process` the module a glob brings, so the glob is
        // always asked as well.
        for (index, glob) in sc.globs.iter().enumerate() {
            if self.globs.insert((scope, index)) {
                let mut full = glob.clone();
                full.push(head.to_string());
                full.extend(rest.iter().cloned());
                self.path(scope, &full);
                self.globs.remove(&(scope, index));
            }
        }
    }
}
