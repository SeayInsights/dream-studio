//! `ds client list|show` and `ds profile list|show`: Python's `core/clients/queries.py` and
//! `core/profiles/queries.py`. These open the authority with a bare `sqlite3.connect` (no
//! migration runs), turn rows into dicts keyed by column name, and print them.

use rusqlite::Connection;

use crate::db;
use crate::pyout::J;

/// A row as `dict(sqlite3.Row)`: the columns in `names`, in that order.
fn record(names: &[&str], row: Vec<J>) -> J {
    J::Obj(names.iter().map(|n| n.to_string()).zip(row).collect())
}

fn projects_of(conn: &Connection, client_id: &str) -> Option<Vec<J>> {
    let rows = db::rows(
        conn,
        concat!(
            "SELECT project_id, name, status FROM business_projects",
            " WHERE client_id = ? AND status NOT IN ('deleted')",
            " ORDER BY name"
        ),
        &[client_id],
    )?;
    Some(
        rows.into_iter()
            .map(|r| record(&["project_id", "name", "status"], r))
            .collect(),
    )
}

const CLIENT: [&str; 4] = ["client_id", "name", "description", "status"];

/// `list_clients` (`ds client list [--include-archived]`).
pub fn list(conn: &Connection, include_archived: bool) -> Option<(J, bool)> {
    let mut sql = "SELECT client_id, name, description, status FROM business_clients".to_string();
    if !include_archived {
        sql += " WHERE status = 'active'";
    }
    sql += " ORDER BY name";
    let clients = db::rows(conn, &sql, &[])?
        .into_iter()
        .map(|r| record(&CLIENT, r))
        .collect();
    Some((
        J::obj([("ok", J::Bool(true)), ("clients", J::Arr(clients))]),
        true,
    ))
}

/// `get_client` and `projects_for_client` (`ds client show ID`).
pub fn show(conn: &Connection, client_id: &str) -> Option<(J, bool)> {
    let row = db::first(
        conn,
        "SELECT client_id, name, description, status FROM business_clients WHERE client_id = ?",
        &[client_id],
    )?;
    let Some(row) = row else {
        return Some((
            J::obj([
                ("ok", J::Bool(false)),
                ("error", J::s(format!("client not found: {client_id}"))),
            ]),
            false,
        ));
    };
    let J::Obj(mut client) = record(&CLIENT, row) else {
        return None;
    };
    client.push((
        "projects".to_string(),
        J::Arr(projects_of(conn, client_id)?),
    ));
    Some((
        J::obj([("ok", J::Bool(true)), ("client", J::Obj(client))]),
        true,
    ))
}

const PROFILE: [&str; 8] = [
    "profile_id",
    "client_id",
    "name",
    "claude_config_dir",
    "mcp_client_name",
    "status",
    "created_at",
    "updated_at",
];
const PROFILE_SELECT: &str = "SELECT profile_id, client_id, name, claude_config_dir, mcp_client_name, status, created_at, updated_at FROM business_profiles";

/// `list_profiles` (`ds profile list`): archived ones left out, most recently updated first.
pub fn profiles(conn: &Connection) -> Option<(J, bool)> {
    let sql = [
        PROFILE_SELECT,
        " WHERE status != 'archived' ORDER BY updated_at DESC",
    ]
    .concat();
    let profiles = db::rows(conn, &sql, &[])?
        .into_iter()
        .map(|r| record(&PROFILE, r))
        .collect();
    Some((
        J::obj([("ok", J::Bool(true)), ("profiles", J::Arr(profiles))]),
        true,
    ))
}

/// `active_profile` (`ds profile show`): the most recently updated active profile.
pub fn active_profile(conn: &Connection) -> Option<(J, bool)> {
    let sql = [
        PROFILE_SELECT,
        " WHERE status = 'active' ORDER BY updated_at DESC LIMIT 1",
    ]
    .concat();
    let doc = match db::first(conn, &sql, &[])? {
        Some(row) => J::obj([("ok", J::Bool(true)), ("profile", record(&PROFILE, row))]),
        None => J::obj([
            ("ok", J::Bool(true)),
            ("profile", J::Null),
            ("message", J::s("No active profile.")),
        ]),
    };
    Some((doc, true))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pyout;

    fn conn() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE business_profiles (profile_id TEXT, client_id TEXT, name TEXT,
               claude_config_dir TEXT, mcp_client_name TEXT, status TEXT, created_at TEXT,
               updated_at TEXT);",
        )
        .unwrap();
        conn
    }

    #[test]
    fn no_active_profile_is_a_message_not_an_error() {
        let conn = conn();
        conn.execute_batch(
            "INSERT INTO business_profiles (profile_id, status, updated_at)
               VALUES ('a', 'archived', '2026-01-01');",
        )
        .unwrap();
        let (doc, ok) = active_profile(&conn).unwrap();
        assert!(ok);
        assert_eq!(
            pyout::dumps_indent2(&doc),
            "{\n  \"ok\": true,\n  \"profile\": null,\n  \"message\": \"No active profile.\"\n}"
        );
    }

    #[test]
    fn the_newest_active_profile_wins_and_archived_ones_are_not_listed() {
        let conn = conn();
        conn.execute_batch(
            "INSERT INTO business_profiles (profile_id, status, updated_at) VALUES
               ('old', 'active', '2026-01-01'), ('new', 'active', '2026-02-01'),
               ('gone', 'archived', '2026-03-01');",
        )
        .unwrap();
        let shown = pyout::dumps_indent2(&active_profile(&conn).unwrap().0);
        assert!(shown.contains("\"profile_id\": \"new\""), "{shown}");
        let listed = pyout::dumps_indent2(&profiles(&conn).unwrap().0);
        assert!(!listed.contains("gone"), "{listed}");
        assert!(
            listed.find("new").unwrap() < listed.find("old").unwrap(),
            "{listed}"
        );
    }

    #[test]
    fn a_missing_table_declines() {
        let conn = Connection::open_in_memory().unwrap();
        assert!(profiles(&conn).is_none());
        assert!(active_profile(&conn).is_none());
    }
}
