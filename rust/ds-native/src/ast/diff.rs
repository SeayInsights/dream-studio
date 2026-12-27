//! What changed between two versions of the functions of a set of files
//! (`pyfunctions.diff_functions`).

use std::collections::{BTreeMap, BTreeSet};

use super::extract::Function;

#[derive(Clone, Debug, PartialEq)]
pub struct Rename {
    pub before: Function,
    pub after: Function,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Changed {
    pub before: Function,
    pub after: Function,
    /// The only difference is the docstring.
    pub docs_only: bool,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct ChangeSet {
    pub added: Vec<Function>,
    pub changed: Vec<Changed>,
    pub removed: Vec<Function>,
    pub renamed: Vec<Rename>,
}

/// Compare per-file function maps (path -> qualname -> function). A rename is a removed and an
/// added function whose normalised bodies are identical; it is reported once, as a rename.
pub fn diff_functions(
    before: &BTreeMap<String, BTreeMap<String, Function>>,
    after: &BTreeMap<String, BTreeMap<String, Function>>,
) -> ChangeSet {
    let mut result = ChangeSet::default();
    let mut removed: Vec<Function> = Vec::new();
    let mut added: Vec<Function> = Vec::new();
    let empty = BTreeMap::new();
    let paths: BTreeSet<&String> = before.keys().chain(after.keys()).collect();
    for path in paths {
        let old = before.get(path).unwrap_or(&empty);
        let new = after.get(path).unwrap_or(&empty);
        let quals: BTreeSet<&String> = old.keys().chain(new.keys()).collect();
        for q in quals {
            match (old.get(q), new.get(q)) {
                (Some(o), Some(n)) => {
                    if o.full_hash != n.full_hash {
                        result.changed.push(Changed {
                            before: o.clone(),
                            after: n.clone(),
                            docs_only: o.body_hash == n.body_hash,
                        });
                    }
                }
                (None, Some(n)) => added.push(n.clone()),
                (Some(o), None) => removed.push(o.clone()),
                (None, None) => {}
            }
        }
    }
    let mut pool = removed;
    for item in added {
        match pool.iter().position(|r| r.fingerprint == item.fingerprint) {
            Some(i) => {
                let m = pool.remove(i);
                result.renamed.push(Rename {
                    before: m,
                    after: item,
                });
            }
            None => result.added.push(item),
        }
    }
    result.removed = pool;
    result
}
