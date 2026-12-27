//! Parity between `ProjectProjection` / `ClientProjection` / `DesignBriefProjection` (Python)
//! and `ds_authority`. Same method as `projections_parity.rs`: the same events on the same
//! clock into two head-schema databases with foreign keys on, every row and return compared.

mod common;

use std::path::Path;

use common::{assert_has_rejection, ev, usable_python};
use ds_authority::{client, design_brief, project};
use rusqlite::Connection;
use serde_json::json;

/// Two clients and three projects: one named, one with a blank name, one already tied to a
/// client. Design briefs need a project and projects may point at a client.
fn seed(db: &Path) {
    let conn = Connection::open(db).unwrap();
    conn.execute_batch(
        "DELETE FROM business_clients;
         INSERT INTO business_clients (client_id, name, status, created_at, updated_at) VALUES
           ('c-1', 'Seeded Client', 'active', 't', 't'), ('c-2', 'Second', 'active', 't', 't');
         INSERT INTO business_projects (project_id, name, description, status, created_at, updated_at, source_event_id) VALUES
           ('p-1', 'Seeded', 'kept', 'active', 't', 't', 'seed-src'), ('p-blank', '', '', 'active', 't', 't', NULL),
           ('p-2', 'Other', NULL, 'active', 't', 't', NULL);
         INSERT INTO business_projects (project_id, name, status, created_at, updated_at, client_id)
           VALUES ('p-owned', 'Owned', 'active', 't', 't', 'c-2');
         INSERT INTO business_design_briefs (brief_id, project_id, status, created_at, updated_at)
           VALUES ('b-seeded', 'p-1', 'draft', 't', 't'), ('b-locked', 'p-1', 'locked', 't', 't');",
    )
    .unwrap();
}

#[test]
fn project_projection_matches_python() {
    let Some(exe) = usable_python() else { return };
    let top = |id: &str| json!({ "project_id": id });
    let evs = vec![
        ev(
            "e1",
            "project.created",
            1,
            top("p-new"),
            json!({"name": "New", "description": "d", "status": "paused"}),
        ),
        ev("e2", "project.created", 2, top("p-bare"), json!({})),
        // A created event for a seeded project keeps the stored name and backfills nothing.
        ev(
            "e3",
            "project.created",
            3,
            top("p-1"),
            json!({"name": "Replaced?", "description": "x"}),
        ),
        // A blank stored name is filled by the later created event.
        ev(
            "e4",
            "project.created",
            4,
            top("p-blank"),
            json!({"name": "Filled", "description": "now"}),
        ),
        ev("e5", "project.deactivated", 5, top("p-new"), json!({})),
        ev("e6", "project.activated", 6, top("p-new"), json!({})),
        ev("e7", "project.deleted", 7, top("p-bare"), json!({})),
        // No created event first: the skeleton row is made.
        ev("e8", "project.deactivated", 8, top("p-skeleton"), json!({})),
        ev(
            "e9",
            "project.client_assigned",
            9,
            top("p-1"),
            json!({"client_id": "c-1"}),
        ),
        ev(
            "e10",
            "project.client_assigned",
            10,
            top("p-owned"),
            json!({"client_id": "c-1"}),
        ),
        // A client that does not exist: the foreign key refuses it.
        ev(
            "e11",
            "project.client_assigned",
            11,
            top("p-2"),
            json!({"client_id": "ghost"}),
        ),
        // No client id at all, and an empty one.
        ev("e12", "project.client_assigned", 12, top("p-2"), json!({})),
        ev(
            "e13",
            "project.client_assigned",
            13,
            top("p-2"),
            json!({"client_id": ""}),
        ),
        // A duplicate event id, even for a different change.
        ev("e1", "project.deleted", 14, top("p-new"), json!({})),
        // Project id from the trace, from the payload, and from nowhere.
        json!({"event_id": "e15", "event_type": "project.created", "event_timestamp": "2026-02-01T10:00:15Z",
               "trace": {"project_id": "p-trace"}, "payload": {"name": "Traced"}}),
        json!({"event_id": "e16", "event_type": "project.created", "event_timestamp": "2026-02-01T10:00:16Z",
               "payload": {"project_id": "p-payload", "name": "Payloaded"}}),
        ev(
            "e17",
            "project.created",
            17,
            json!({}),
            json!({"name": "Nobody"}),
        ),
        // Top-level id wins over the trace id, which wins over the payload id.
        json!({"event_id": "e18", "event_type": "project.created", "event_timestamp": "2026-02-01T10:00:18Z",
               "project_id": "p-top", "trace": {"project_id": "p-t2"}, "payload": {"project_id": "p-p2", "name": "Order"}}),
        json!({"event_id": "e19", "event_type": "project.created", "event_timestamp": "2026-02-01T10:00:19Z",
               "project_id": "", "trace": {"project_id": "p-t3"}, "payload": {"project_id": "p-p3"}}),
        ev("e20", "project.renamed", 20, top("p-1"), json!({})),
        ev(
            "e21",
            "project.created",
            21,
            top("p-uni"),
            json!({"name": "café 日本", "description": 7}),
        ),
        // A falsy status falls back to active; a numeric name is stored as given.
        ev(
            "e22",
            "project.created",
            22,
            top("p-falsy"),
            json!({"name": 5, "status": ""}),
        ),
    ];
    let results = common::run(
        &exe,
        "core.projections.project_projection:ProjectProjection",
        "business_projects",
        "project_id",
        &evs,
        project::apply_event_at,
        seed,
    );
    assert_has_rejection(&results);
}

#[test]
fn client_projection_matches_python() {
    let Some(exe) = usable_python() else { return };
    let pay = |id: &str, name: &str| json!({"client_id": id, "name": name, "description": "d"});
    let evs = vec![
        ev("c1", "client.created", 1, json!({}), pay("c-new", "New")),
        // A second created event for the same client is ignored, not merged.
        ev(
            "c2",
            "client.created",
            2,
            json!({}),
            pay("c-new", "Changed"),
        ),
        ev(
            "c3",
            "client.created",
            3,
            json!({}),
            json!({"client_id": "c-bare"}),
        ),
        // The client id falls back to the event's project id; the payload id wins when both are set.
        ev(
            "c4",
            "client.created",
            4,
            json!({"project_id": "c-from-project"}),
            json!({"name": "FromProject"}),
        ),
        ev(
            "c5",
            "client.created",
            5,
            json!({"project_id": "c-ignored"}),
            pay("c-payload-wins", "Wins"),
        ),
        ev(
            "c6",
            "client.archived",
            6,
            json!({}),
            json!({"client_id": "c-new"}),
        ),
        ev(
            "c7",
            "client.deleted",
            7,
            json!({}),
            json!({"client_id": "c-bare"}),
        ),
        // Archiving a client that does not exist updates nothing but still returns 1.
        ev(
            "c8",
            "client.archived",
            8,
            json!({}),
            json!({"client_id": "c-missing"}),
        ),
        // Re-creating an archived client leaves it archived.
        ev("c9", "client.created", 9, json!({}), pay("c-new", "Again")),
        // No id at all; an unhandled type.
        ev(
            "c10",
            "client.created",
            10,
            json!({}),
            json!({"name": "Nobody"}),
        ),
        ev(
            "c11",
            "client.renamed",
            11,
            json!({}),
            json!({"client_id": "c-new"}),
        ),
        // No timestamp, an empty one, and a seeded client being archived.
        json!({"event_id": "c12", "event_type": "client.created", "payload": {"client_id": "c-no-ts", "name": "NoTs"}}),
        json!({"event_id": "c13", "event_type": "client.created", "event_timestamp": "", "payload": {"client_id": "c-empty-ts"}}),
        ev(
            "c14",
            "client.archived",
            14,
            json!({}),
            json!({"client_id": "c-1"}),
        ),
        ev(
            "c15",
            "client.created",
            15,
            json!({}),
            json!({"client_id": "c-uni", "name": "café 日本", "description": ""}),
        ),
        // The same event id twice is NOT deduplicated here: the table keeps no event ids.
        ev(
            "c15",
            "client.deleted",
            16,
            json!({}),
            json!({"client_id": "c-uni"}),
        ),
    ];
    common::run(
        &exe,
        "core.projections.client_projection:ClientProjection",
        "business_clients",
        "client_id",
        &evs,
        client::apply_event_at,
        seed,
    );
}

#[test]
fn design_brief_projection_matches_python() {
    let Some(exe) = usable_python() else { return };
    let t =
        |brief: &str, project: &str| json!({"trace": {"brief_id": brief, "project_id": project}});
    let upd = |field: &str, value: serde_json::Value| json!({"field": field, "new_value": value});
    let evs = vec![
        ev(
            "d1",
            "design_brief.created",
            1,
            t("b-new", "p-1"),
            json!({"status": "review"}),
        ),
        ev(
            "d2",
            "design_brief.created",
            2,
            t("b-draft", "p-2"),
            json!({}),
        ),
        ev(
            "d3",
            "design_brief.updated",
            3,
            t("b-new", "p-1"),
            upd("purpose", json!("ship")),
        ),
        ev(
            "d4",
            "design_brief.updated",
            4,
            t("b-new", "p-1"),
            upd("tone", json!({"a": 1})),
        ),
        // A field that is not one of the writable columns, and no field at all.
        ev(
            "d5",
            "design_brief.updated",
            5,
            t("b-new", "p-1"),
            upd("status", json!("hacked")),
        ),
        ev(
            "d6",
            "design_brief.updated",
            6,
            t("b-new", "p-1"),
            json!({"new_value": "x"}),
        ),
        ev(
            "d7",
            "design_brief.updated",
            7,
            t("b-new", "p-1"),
            upd("audience", json!(null)),
        ),
        ev("d8", "design_brief.locked", 8, t("b-new", "p-1"), json!({})),
        // A locked brief ignores updates, relocking and keeps its state.
        ev(
            "d9",
            "design_brief.updated",
            9,
            t("b-new", "p-1"),
            upd("purpose", json!("late")),
        ),
        ev(
            "d10",
            "design_brief.locked",
            10,
            t("b-new", "p-1"),
            json!({}),
        ),
        ev(
            "d11",
            "design_brief.deleted",
            11,
            t("b-new", "p-1"),
            json!({}),
        ),
        // Events for a brief that has no created event: the skeleton is made when a project is given.
        ev(
            "d12",
            "design_brief.updated",
            12,
            t("b-skeleton", "p-2"),
            upd("font_pairing", json!("serif")),
        ),
        // No project: no skeleton, so the update touches nothing.
        ev(
            "d13",
            "design_brief.updated",
            13,
            json!({"payload": {}}),
            json!({"brief_id": "b-orphan", "field": "tone", "new_value": "x"}),
        ),
        // A project that is not registered: the foreign key refuses it.
        ev(
            "d14",
            "design_brief.created",
            14,
            t("b-ghost", "ghost"),
            json!({}),
        ),
        // Ids from the payload, with the trace winning when both are present.
        ev(
            "d15",
            "design_brief.created",
            15,
            json!({}),
            json!({"brief_id": "b-payload", "project_id": "p-1"}),
        ),
        ev(
            "d16",
            "design_brief.created",
            16,
            json!({"trace": {"brief_id": "b-trace-wins"}}),
            json!({"brief_id": "b-payload-loses", "project_id": "p-2"}),
        ),
        ev(
            "d17",
            "design_brief.created",
            17,
            json!({}),
            json!({"status": "x"}),
        ),
        // Duplicate event id; seeded locked brief; an unhandled type.
        ev(
            "d1",
            "design_brief.deleted",
            18,
            t("b-draft", "p-2"),
            json!({}),
        ),
        ev(
            "d19",
            "design_brief.updated",
            19,
            t("b-locked", "p-1"),
            upd("brand_tokens", json!("tok")),
        ),
        ev(
            "d20",
            "design_brief.deleted",
            20,
            t("b-locked", "p-1"),
            json!({}),
        ),
        ev(
            "d21",
            "design_brief.renamed",
            21,
            t("b-draft", "p-2"),
            json!({}),
        ),
        ev(
            "d22",
            "design_brief.updated",
            22,
            t("b-seeded", "p-1"),
            upd("raw_output", json!("café 日本")),
        ),
        ev(
            "d23",
            "design_brief.updated",
            23,
            t("b-seeded", "p-1"),
            upd("design_system", json!(3)),
        ),
        // A trace project id wins over a payload one, on a brand-new brief.
        ev(
            "d24",
            "design_brief.created",
            24,
            json!({"trace": {"brief_id": "b-order", "project_id": "p-1"}}),
            json!({"project_id": "p-2"}),
        ),
        // A created event for a brief that already has a project and a source event keeps both.
        ev(
            "d25",
            "design_brief.created",
            25,
            t("b-seeded", "p-2"),
            json!({}),
        ),
        // Locking a brief, then locking it again, leaves the second event no trace.
        ev(
            "d26",
            "design_brief.locked",
            26,
            t("b-seeded", "p-1"),
            json!({}),
        ),
        ev(
            "d27",
            "design_brief.locked",
            27,
            t("b-seeded", "p-1"),
            json!({}),
        ),
    ];
    let results = common::run(
        &exe,
        "core.projections.design_brief_projection:DesignBriefProjection",
        "business_design_briefs",
        "brief_id",
        &evs,
        design_brief::apply_event_at,
        seed,
    );
    assert_has_rejection(&results);
}
