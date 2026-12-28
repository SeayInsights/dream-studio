//! `ds mcp token` and `ds mcp client list`: the two reads of the MCP bearer-token file,
//! `interfaces/cli/commands/mcp.py` over `integrations/mcp/auth.py`.
//!
//! The file is `<home>/state/mcp-token.json`. Neither command touches the authority.
//!
//! `mcp token` answers only when a root token is already stored (Python then prints it and
//! writes nothing); with none it generates one (`secrets.token_urlsafe(32)`) and writes the
//! file, which is Python's. `mcp client list` reads and never writes. Declined: no home to
//! resolve, a token file that is not UTF-8 (a traceback), a `clients` value that is not an
//! object or a client record that is not one.
//!
//! The two writers `serve` and `client add|revoke|rotate` / `token --rotate` need a flag or a
//! positional the router never forwards, and a random token or the clock in their output.

use ds_authority::pyjson::{loads, LoadError, PyJson};

use super::pyout::{dict, print_json};
use super::{pyout, Env, Outcome};

/// `_read_doc`: the stored document as a dict. `Some(None)` is the empty document Python
/// substitutes for an absent, unreadable or non-object file; `None` declines.
fn read_doc(home: Option<&str>, env: &Env) -> Option<Option<PyJson>> {
    let at = pyout::locate(home, env)?;
    let path = at.home.join("state").join("mcp-token.json");
    if !path.is_file() {
        return Some(None);
    }
    let bytes = match std::fs::read(&path) {
        Ok(b) => b,
        Err(_) => return Some(None),
    };
    let body = String::from_utf8(bytes).ok()?;
    match loads(&body) {
        Ok(doc @ PyJson::Dict(_)) => Some(Some(doc)),
        Ok(_) => Some(None),
        Err(LoadError::Decode(_)) => Some(None),
        Err(LoadError::Unsupported(_)) => None,
    }
}

pub fn token(home: Option<&str>, env: &Env) -> Option<Outcome> {
    let doc = read_doc(home, env)??;
    // `ensure_token`: an existing non-empty string is returned as is and nothing is written.
    let PyJson::Str(token) = doc.get("token")? else {
        return None;
    };
    if token.is_empty() {
        return None;
    }
    let out = dict(vec![
        ("ok", PyJson::Bool(true)),
        ("created", PyJson::Bool(false)),
        ("token", PyJson::Str(token.clone())),
    ]);
    Some(Outcome {
        stderr: String::new(),
        stdout: print_json(&out),
        code: 0,
    })
}

pub fn client_list(home: Option<&str>, env: &Env) -> Option<Outcome> {
    let clients = match read_doc(home, env)? {
        None => PyJson::Dict(Vec::new()),
        Some(doc) => match doc.get("clients") {
            None => PyJson::Dict(Vec::new()),
            Some(c @ PyJson::Dict(_)) => c.clone(),
            Some(_) => return None,
        },
    };
    let PyJson::Dict(items) = clients else {
        return None;
    };
    let mut listed = Vec::new();
    for (name, record) in items {
        let PyJson::Dict(fields) = record else {
            return None;
        };
        let kept = fields
            .into_iter()
            .filter(|(k, _)| k != "token_hash")
            .collect();
        listed.push((name, PyJson::Dict(kept)));
    }
    let out = dict(vec![
        ("ok", PyJson::Bool(true)),
        ("clients", PyJson::Dict(listed)),
    ]);
    Some(Outcome {
        stderr: String::new(),
        stdout: print_json(&out),
        code: 0,
    })
}
