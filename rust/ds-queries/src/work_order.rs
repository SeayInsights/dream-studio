//! `ds work-order list`, `tasks` and `show <id>`, and `ds task list`: Python's
//! `core/work_orders/queries.py` (`list_work_orders`, `list_tasks`, `get_work_order`) and the
//! `print(json.dumps(result, indent=2))` in `interfaces/cli/commands/work_order_*.py`.

use std::collections::HashMap;

use ds_authority::pyjson::{self, LoadError, PyJson};
use ds_authority::pytext;
use rusqlite::Connection;

use crate::db;
use crate::pyout::J;

/// The SQL of `list_work_orders`, with the optional filter placed where Python puts it.
fn list_sql(where_clause: &str) -> String {
    [
        concat!(
            "SELECT wo.work_order_id, wo.title, wo.work_order_type, wo.status,",
            " wo.priority,",
            " m.title AS milestone_title",
            " FROM business_work_orders wo",
            " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id",
            " "
        ),
        where_clause,
        concat!(
            " ORDER BY CASE wo.priority",
            " WHEN 'blocker' THEN 0 WHEN 'defect' THEN 1 WHEN 'normal' THEN 2",
            " WHEN 'backlog' THEN 3 ELSE 2 END,",
            " wo.created_at ASC"
        ),
    ]
    .concat()
}

/// `list_work_orders`: the document, and whether it is `ok`.
pub fn list(conn: &Connection, project: Option<&str>, status: Option<&str>) -> Option<(J, bool)> {
    let mut conditions: Vec<&str> = Vec::new();
    let mut params: Vec<&str> = Vec::new();
    // `if project_id:` -- an empty string is no filter.
    if let Some(p) = project.filter(|p| !p.is_empty()) {
        conditions.push("wo.project_id = ?");
        params.push(p);
    }
    if let Some(s) = status.filter(|s| !s.is_empty()) {
        conditions.push("wo.status = ?");
        params.push(s);
    }
    let where_clause = if conditions.is_empty() {
        String::new()
    } else {
        format!("WHERE {}", conditions.join(" AND "))
    };
    let rows = db::rows(conn, &list_sql(&where_clause), &params)?;
    let work_orders = rows
        .into_iter()
        .map(|mut r| {
            let milestone = r.pop()?;
            let priority = r.pop()?;
            let status = r.pop()?;
            let kind = r.pop()?;
            let title = r.pop()?;
            let id = r.pop()?;
            Some(J::obj([
                ("id", id),
                ("title", title),
                ("type", kind.or_empty()),
                ("status", status),
                ("priority", priority),
                ("milestone", milestone.or_empty()),
            ]))
        })
        .collect::<Option<Vec<_>>>()?;
    Some((
        J::obj([("ok", J::Bool(true)), ("work_orders", J::Arr(work_orders))]),
        true,
    ))
}

fn not_found(work_order_id: &str) -> (J, bool) {
    (
        J::obj([
            ("ok", J::Bool(false)),
            (
                "error",
                J::s(format!("Work order not found: {work_order_id}")),
            ),
        ]),
        false,
    )
}

/// `list_tasks` (`ds work-order tasks ID [--verbose]`, `ds task list ID [--verbose]`).
pub fn tasks(conn: &Connection, work_order_id: &str, verbose: bool) -> Option<(J, bool)> {
    let found = db::first(
        conn,
        "SELECT work_order_id, title FROM business_work_orders WHERE work_order_id = ?",
        &[work_order_id],
    )?;
    if found.is_none() {
        return Some(not_found(work_order_id));
    }
    let has_ac = verbose
        && db::rows(conn, "PRAGMA table_info(business_tasks)", &[])?
            .iter()
            .any(|r| r.get(1).and_then(J::as_str) == Some("acceptance_criteria"));
    let select_cols = if verbose {
        let extra = if has_ac { ", acceptance_criteria" } else { "" };
        format!("task_id, title, status, description{extra}")
    } else {
        "task_id, title, status".to_string()
    };
    let rows = db::rows(
        conn,
        &format!(
            "SELECT {select_cols} FROM business_tasks WHERE work_order_id = ? ORDER BY created_at ASC"
        ),
        &[work_order_id],
    )?;
    let mut tasks = Vec::new();
    for row in rows {
        let mut it = row.into_iter();
        let (id, title, status) = (it.next()?, it.next()?, it.next()?);
        let desc = if verbose { it.next() } else { None };
        let ac = if verbose && has_ac { it.next() } else { None };
        let indicator = match status.as_str() {
            Some("complete") => "[x]",
            Some("in_progress") => "[~]",
            _ => "[ ]",
        };
        let mut entry = vec![
            ("task_id".to_string(), id),
            ("title".to_string(), title),
            ("status".to_string(), status),
            ("indicator".to_string(), J::s(indicator)),
        ];
        if verbose {
            entry.push(("description".to_string(), desc?));
            if let Some(ac) = ac.filter(J::truthy) {
                entry.push(("acceptance_criteria".to_string(), ac));
            }
        }
        tasks.push(J::Obj(entry));
    }
    Some((
        J::obj([
            ("ok", J::Bool(true)),
            ("work_order_id", J::s(work_order_id)),
            ("tasks", J::Arr(tasks)),
        ]),
        true,
    ))
}

/// `core.work_orders.admission.DECLARED_PREFIX`.
const DECLARED_PREFIX: &str = "Filed with no executable criterion, on a declared reason:";

/// One end of a dependency edge: `{work_order_id, title, status}`, `status` `missing` for an
/// id that is not a work order any more.
fn edge_end(titles: &HashMap<String, (J, J)>, other: &J) -> Option<J> {
    let id = other.as_str()?;
    let (title, status) = titles
        .get(id)
        .cloned()
        .unwrap_or((J::Null, J::s("missing")));
    Some(J::obj([
        ("work_order_id", J::s(id)),
        ("title", title),
        ("status", status),
    ]))
}

type Edges = HashMap<String, Vec<J>>;

/// `_dependency_edges`: (depends_on, blocks) by work order id.
fn dependency_edges(conn: &Connection) -> Option<(Edges, Edges)> {
    let mut titles: HashMap<String, (J, J)> = HashMap::new();
    for r in db::rows(
        conn,
        "SELECT work_order_id, title, status FROM business_work_orders",
        &[],
    )? {
        let mut it = r.into_iter();
        let id = it.next()?;
        titles.insert(id.as_str()?.to_string(), (it.next()?, it.next()?));
    }
    let mut depends_on: Edges = HashMap::new();
    let mut blocks: Edges = HashMap::new();
    for r in db::rows(
        conn,
        "SELECT work_order_id, depends_on_id FROM work_order_dependencies ORDER BY created_at ASC",
        &[],
    )? {
        let (waiting, needed) = (r.first()?, r.get(1)?);
        depends_on
            .entry(waiting.as_str()?.to_string())
            .or_default()
            .push(edge_end(&titles, needed)?);
        blocks
            .entry(needed.as_str()?.to_string())
            .or_default()
            .push(edge_end(&titles, waiting)?);
    }
    Some((depends_on, blocks))
}

/// `_boundary_amendments`: the boundary's amendment history, a payload that does not parse
/// reported as such.
fn boundary_amendments(conn: &Connection, work_order_id: &str) -> Option<Vec<J>> {
    let rows = db::rows(
        conn,
        concat!(
            "SELECT event_timestamp, payload FROM business_canonical_events",
            " WHERE work_order_id = ? AND event_type = 'work_order.boundary_amended'",
            " ORDER BY event_timestamp ASC, received_at ASC"
        ),
        &[work_order_id],
    )?;
    let mut history = Vec::new();
    for r in rows {
        let mut it = r.into_iter();
        let (stamp, raw) = (it.next()?, it.next()?);
        let unparsable = || {
            J::obj([
                ("at", stamp.clone()),
                ("error", J::s("payload could not be parsed")),
            ])
        };
        let payload: Option<PyJson> = match &raw {
            // `json.loads(raw)`: a ValueError is reported; any other document that is not
            // an object makes `payload.get` raise AttributeError, which Python does not catch.
            J::Str(text) => match pyjson::loads(text) {
                Ok(doc @ PyJson::Dict(_)) => Some(doc),
                Ok(_) => return None,
                Err(LoadError::Decode(_)) => None,
                Err(LoadError::Unsupported(_)) => return None,
            },
            // `dict(raw or {})`: a falsy value is `{}`; a number is a TypeError, reported.
            J::Null => Some(PyJson::Dict(Vec::new())),
            J::Int(_) | J::Real(_) if !raw.truthy() => Some(PyJson::Dict(Vec::new())),
            J::Int(_) | J::Real(_) => None,
            _ => return None,
        };
        match payload {
            None => history.push(unparsable()),
            Some(doc) => {
                let get = |key: &str| doc.get(key).map(J::from).unwrap_or(J::Null);
                history.push(J::obj([
                    ("at", stamp),
                    ("previous", get("previous")),
                    ("module_boundary", get("module_boundary")),
                    ("reason", get("reason")),
                ]));
            }
        }
    }
    Some(history)
}

/// `get_work_order` (`ds work-order show ID`).
pub fn show(conn: &Connection, work_order_id: &str) -> Option<(J, bool)> {
    let row = db::first(
        conn,
        concat!(
            "SELECT wo.work_order_id, wo.title, wo.description, wo.work_order_type,",
            " wo.priority, wo.status, wo.project_id, wo.milestone_id, m.title,",
            " wo.originating_symptom, wo.sequence_order",
            " FROM business_work_orders wo",
            " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id",
            " WHERE wo.work_order_id = ?"
        ),
        &[work_order_id],
    )?;
    let Some(row) = row else {
        return Some(not_found(work_order_id));
    };
    let task_rows = db::rows(
        conn,
        concat!(
            "SELECT task_id, title, status, description, acceptance_criteria",
            " FROM business_tasks WHERE work_order_id = ? ORDER BY created_at ASC"
        ),
        &[work_order_id],
    )?;
    let (depends_on, blocks) = dependency_edges(conn)?;
    let amendments = boundary_amendments(conn, work_order_id)?;

    // `description = row[2] or ""`, then `len(description)` and a regex over it: a number
    // stored in the column would raise in Python.
    let description = row[2].clone().or_empty();
    let description_text = db::text(&description)?;
    let mut tasks = Vec::new();
    for t in task_rows {
        let mut it = t.into_iter();
        let (id, title, status, desc, ac) =
            (it.next()?, it.next()?, it.next()?, it.next()?, it.next()?);
        // `if t_desc and DECLARED_PREFIX in t_desc`: `in` needs a str.
        let why = if desc.truthy() {
            let text = db::text(&desc)?;
            text.split_once(DECLARED_PREFIX)
                .map(|(_, after)| pytext::strip(after).to_string())
        } else {
            None
        };
        let mut entry = vec![
            ("task_id".to_string(), id),
            ("title".to_string(), title),
            ("status".to_string(), status),
            ("description".to_string(), desc),
            ("acceptance_criteria".to_string(), ac),
        ];
        if let Some(why) = why {
            entry.push(("why".to_string(), J::Str(why)));
        }
        tasks.push(J::Obj(entry));
    }
    let key = row[0].as_str()?.to_string();
    let globs = ds_doors::admission::boundary_globs(description_text);
    let doc = J::obj([
        ("ok", J::Bool(true)),
        ("work_order_id", row[0].clone()),
        ("title", row[1].clone()),
        ("description", description.clone()),
        (
            "description_length",
            J::Int(description_text.chars().count() as i64),
        ),
        ("type", row[3].clone().or_empty()),
        ("priority", row[4].clone()),
        ("status", row[5].clone()),
        ("project_id", row[6].clone()),
        (
            "milestone",
            J::obj([("id", row[7].clone()), ("title", row[8].clone().or_empty())]),
        ),
        ("originating_symptom", row[9].clone()),
        ("sequence_order", row[10].clone()),
        (
            "module_boundary",
            J::Arr(globs.into_iter().map(J::Str).collect()),
        ),
        ("boundary_amendments", J::Arr(amendments)),
        ("tasks", J::Arr(tasks)),
        (
            "depends_on",
            J::Arr(depends_on.get(&key).cloned().unwrap_or_default()),
        ),
        (
            "blocks",
            J::Arr(blocks.get(&key).cloned().unwrap_or_default()),
        ),
    ]);
    Some((doc, true))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The three tables the reads touch, with only the columns they select.
    fn conn() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch(
            "CREATE TABLE business_work_orders (work_order_id TEXT PRIMARY KEY, project_id TEXT,
               milestone_id TEXT, title TEXT, status TEXT, created_at TEXT, description TEXT,
               work_order_type TEXT, sequence_order INTEGER, originating_symptom TEXT,
               priority TEXT NOT NULL DEFAULT 'normal');
             CREATE TABLE business_milestones (milestone_id TEXT PRIMARY KEY, title TEXT);
             CREATE TABLE business_tasks (task_id TEXT PRIMARY KEY, work_order_id TEXT, title TEXT,
               description TEXT, status TEXT, created_at TEXT, acceptance_criteria TEXT);
             CREATE TABLE work_order_dependencies (work_order_id TEXT, depends_on_id TEXT,
               created_at TEXT);
             CREATE TABLE business_canonical_events (event_id TEXT PRIMARY KEY, received_at TEXT,
               event_type TEXT, event_timestamp TEXT, payload JSON, work_order_id TEXT);
             INSERT INTO business_work_orders (work_order_id, title, status, created_at, description)
               VALUES ('w1', 'one', 'created', '2026-01-01', 'd');",
        )
        .unwrap();
        conn
    }

    fn amend(conn: &Connection, payload: &str) {
        conn.execute(
            "INSERT INTO business_canonical_events VALUES ('e' || abs(random()), '2026-01-01',
               'work_order.boundary_amended', '2026-01-01', ?1, 'w1')",
            [payload],
        )
        .unwrap();
    }

    fn history(conn: &Connection) -> Option<Vec<J>> {
        boundary_amendments(conn, "w1")
    }

    #[test]
    fn a_value_python_cannot_write_or_slice_is_not_answered() {
        let c = conn();
        // A BLOB title: `json.dumps` raises TypeError in Python.
        c.execute("UPDATE business_work_orders SET title = x'00ff'", [])
            .unwrap();
        assert_eq!(list(&c, None, None), None);
        assert_eq!(show(&c, "w1"), None);
        // A description that is a number cannot be measured or searched.
        let c = conn();
        c.execute(
            "UPDATE business_work_orders SET description = 5 WHERE 1",
            [],
        )
        .unwrap();
        // The column has TEXT affinity, so SQLite stores it as the text "5": answered.
        assert!(show(&c, "w1").is_some());
        // Text that is not UTF-8 is an OperationalError in Python.
        let c = conn();
        c.execute(
            "UPDATE business_work_orders SET title = CAST(x'c328' AS TEXT)",
            [],
        )
        .unwrap();
        assert_eq!(list(&c, None, None), None);
        // A SQL error (a table the schema lacks) is a refusal, not an answer.
        c.execute_batch("DROP TABLE business_milestones").unwrap();
        assert_eq!(list(&c, None, None), None);
    }

    #[test]
    fn an_amendment_payload_is_read_the_way_python_reads_it() {
        let c = conn();
        amend(&c, "{\"previous\": 1, \"reason\": \"r\"}");
        amend(&c, "not json");
        amend(&c, "123");
        amend(&c, "0");
        let h = history(&c).unwrap();
        assert_eq!(h.len(), 4);
        let text = crate::pyout::dumps_indent2(&J::Arr(h));
        // Rows come back in event_timestamp/received_at order; every one is present.
        assert_eq!(text.matches("payload could not be parsed").count(), 2);
        assert!(text.contains("\"previous\": 1"));
        assert!(text.contains("\"module_boundary\": null"));
        // A document that is not an object makes Python's `.get` raise: not answered.
        for not_an_object in ["[1]", "null", "\"s\"", "1.5", "true"] {
            let c = conn();
            amend(&c, not_an_object);
            // `1.5` is stored as a REAL by the column's affinity, and `dict(1.5)` is a
            // TypeError that Python reports as an unparsable payload instead.
            let got = history(&c);
            if not_an_object == "1.5" {
                assert_eq!(got.unwrap().len(), 1);
            } else {
                assert_eq!(got, None, "{not_an_object}");
            }
        }
        // A BLOB payload is not answered.
        let c = conn();
        c.execute(
            "INSERT INTO business_canonical_events VALUES ('e', '2026-01-01',
               'work_order.boundary_amended', '2026-01-01', x'7b7d', 'w1')",
            [],
        )
        .unwrap();
        assert_eq!(history(&c), None);
    }

    #[test]
    fn the_exit_code_follows_ok() {
        let c = conn();
        assert!(list(&c, None, None).unwrap().1);
        assert!(!tasks(&c, "nope", false).unwrap().1);
        assert!(!show(&c, "nope").unwrap().1);
        assert!(tasks(&c, "w1", true).unwrap().1);
    }
}
