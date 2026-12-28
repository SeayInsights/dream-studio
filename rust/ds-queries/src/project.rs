//! `ds project list|status|next` and `ds milestone list`: Python's `core/projects/queries.py`
//! (`get_project_list`, `get_project_status`, `get_next_work_order`) and
//! `core/milestones/queries.py` (`list_milestones`) behind
//! `print(json.dumps(result, indent=2))`.

use rusqlite::Connection;

use crate::db;
use crate::pyout::J;

fn listing(rows: Vec<Vec<J>>) -> Option<J> {
    let projects = rows
        .into_iter()
        .map(|r| {
            let mut it = r.into_iter();
            Some(J::obj([
                ("project_id", it.next()?),
                ("name", it.next()?),
                ("description", it.next()?),
                ("status", it.next()?),
                ("created_at", it.next()?),
            ]))
        })
        .collect::<Option<Vec<_>>>()?;
    Some(J::obj([
        ("ok", J::Bool(true)),
        ("projects", J::Arr(projects)),
    ]))
}

/// `get_project_list`: `--status S` (default `active`) and `--include-deleted`.
pub fn list(conn: &Connection, status_filter: &str, include_deleted: bool) -> Option<(J, bool)> {
    const COLUMNS: &str =
        "SELECT project_id, name, description, status, created_at FROM business_projects";
    let rows = if include_deleted {
        db::rows(conn, &[COLUMNS, " ORDER BY created_at DESC"].concat(), &[])?
    } else if status_filter == "all" {
        // 'all' means every non-deleted status; --include-deleted adds the deleted rows.
        db::rows(
            conn,
            &[
                COLUMNS,
                " WHERE status != 'deleted' ORDER BY created_at DESC",
            ]
            .concat(),
            &[],
        )?
    } else {
        db::rows(
            conn,
            &[COLUMNS, " WHERE status = ? ORDER BY created_at DESC"].concat(),
            &[status_filter],
        )?
    };
    Some((listing(rows)?, true))
}

/// `get_project_status`.
pub fn status(conn: &Connection, project_id: &str) -> Option<(J, bool)> {
    let proj = db::first(
        conn,
        "SELECT project_id, name, status FROM business_projects WHERE project_id = ?",
        &[project_id],
    )?;
    let Some(proj) = proj else {
        return Some((
            J::obj([
                ("ok", J::Bool(false)),
                ("error", J::s(format!("Project not found: {project_id}"))),
            ]),
            false,
        ));
    };
    let milestones = db::count(
        conn,
        "SELECT COUNT(*) FROM business_milestones WHERE project_id = ?",
        &[project_id],
    )?;
    let work_orders = db::count(
        conn,
        "SELECT COUNT(*) FROM business_work_orders WHERE project_id = ?",
        &[project_id],
    )?;
    let open = db::count(
        conn,
        "SELECT COUNT(*) FROM business_work_orders WHERE project_id = ? AND status = 'created'",
        &[project_id],
    )?;
    let mut it = proj.into_iter();
    Some((
        J::obj([
            ("ok", J::Bool(true)),
            ("project_id", it.next()?),
            ("name", it.next()?),
            ("status", it.next()?),
            ("milestone_count", J::Int(milestones)),
            ("work_order_count", J::Int(work_orders)),
            ("open_work_order_count", J::Int(open)),
        ]),
        true,
    ))
}

/// `get_next_work_order`: the in-progress work order first, else the first unblocked
/// `created` one; NULL milestone order last, NULL sequence order last, then age.
pub fn next(conn: &Connection, project_id: &str) -> Option<(J, bool)> {
    let in_progress = db::first(
        conn,
        concat!(
            "SELECT wo.work_order_id, wo.title, wo.work_order_type, m.title AS milestone_title",
            " FROM business_work_orders wo",
            " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id",
            " WHERE wo.project_id = ? AND wo.status = 'in_progress'",
            " ORDER BY m.order_index IS NULL, m.order_index ASC, wo.sequence_order ASC NULLS LAST, wo.created_at ASC",
            " LIMIT 1"
        ),
        &[project_id],
    )?;
    let row = match in_progress {
        Some(row) => Some(row),
        None => db::first(
            conn,
            concat!(
                "SELECT wo.work_order_id, wo.title, wo.work_order_type, m.title AS milestone_title",
                " FROM business_work_orders wo",
                " LEFT JOIN business_milestones m ON wo.milestone_id = m.milestone_id",
                " WHERE wo.project_id = ? AND wo.status = 'created'",
                " AND NOT EXISTS (",
                "   SELECT 1 FROM work_order_dependencies dep",
                "   INNER JOIN business_work_orders dep_wo",
                "     ON dep.depends_on_id = dep_wo.work_order_id",
                "   WHERE dep.work_order_id = wo.work_order_id",
                "     AND dep_wo.status != 'closed'",
                " )",
                " ORDER BY m.order_index IS NULL, m.order_index ASC, wo.sequence_order ASC NULLS LAST,",
                "          wo.created_at ASC LIMIT 1"
            ),
            &[project_id],
        )?,
    };
    let Some(row) = row else {
        return Some((
            J::obj([
                ("ok", J::Bool(true)),
                ("work_order", J::Null),
                ("message", J::s("No open work orders")),
            ]),
            true,
        ));
    };
    let mut it = row.into_iter();
    let id = it.next()?;
    // The f-string `ds work-order start {wo_id}` formats whatever the column holds; only a
    // string is the same in both.
    let command = format!("ds work-order start {}", id.as_str()?);
    Some((
        J::obj([
            ("ok", J::Bool(true)),
            (
                "work_order",
                J::obj([
                    ("work_order_id", id),
                    ("title", it.next()?),
                    ("work_order_type", it.next()?),
                    ("milestone", it.next()?.or_empty()),
                    ("next_command", J::Str(command)),
                ]),
            ),
        ]),
        true,
    ))
}

/// `list_milestones` (`ds milestone list PROJECT`): each milestone with its work-order count.
pub fn milestones(conn: &Connection, project_id: &str) -> Option<(J, bool)> {
    let rows = db::rows(
        conn,
        concat!(
            "SELECT milestone_id, title, status FROM business_milestones",
            " WHERE project_id = ? ORDER BY created_at ASC"
        ),
        &[project_id],
    )?;
    let mut milestones = Vec::new();
    for row in rows {
        let mut it = row.into_iter();
        let (id, title, status) = (it.next()?, it.next()?, it.next()?);
        let full = id.as_str()?.to_string();
        let count = db::count(
            conn,
            "SELECT COUNT(*) FROM business_work_orders WHERE milestone_id = ?",
            &[&full],
        )?;
        milestones.push(J::obj([
            ("milestone_id", J::Str(full.chars().take(8).collect())),
            ("milestone_id_full", id),
            ("title", title),
            ("status", status),
            ("work_order_count", J::Int(count)),
            ("depends_on", J::Null),
        ]));
    }
    Some((
        J::obj([("ok", J::Bool(true)), ("milestones", J::Arr(milestones))]),
        true,
    ))
}
