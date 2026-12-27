//! The projections the engine dispatches to, with the declarations the Python classes carry.

use ds_authority::{client, design_brief, milestone, project, projection, task};
use rusqlite::Connection;
use serde_json::Value;

use crate::time::Instant;

/// Exponential backoff: the delay before attempt `n` is `base * factor^n` seconds.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct RetryPolicy {
    pub max_retries: i64,
    pub base_delay_seconds: f64,
    pub backoff_factor: f64,
}

impl RetryPolicy {
    pub const DEFAULT: RetryPolicy = RetryPolicy {
        max_retries: 3,
        base_delay_seconds: 1.0,
        backoff_factor: 2.0,
    };

    pub fn delay_for(&self, attempt: i64) -> f64 {
        self.base_delay_seconds * self.backoff_factor.powi(attempt as i32)
    }

    pub fn next_retry_at(&self, now: Instant, attempt: i64) -> String {
        now.plus_seconds(self.delay_for(attempt)).isoformat()
    }
}

/// Which canonical table a projection reads.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Source {
    Business,
    Ai,
    Both,
}

impl Source {
    pub fn sources(self) -> &'static [&'static str] {
        match self {
            Source::Business => &["business"],
            Source::Ai => &["ai"],
            Source::Both => &["business", "ai"],
        }
    }
}

pub type Handler = fn(&Connection, &Value, &str) -> ds_authority::Result<usize>;

#[derive(Clone, Copy)]
pub struct Projection {
    pub name: &'static str,
    pub consumed_event_types: &'static [&'static str],
    pub source: Source,
    pub target_tables: &'static [&'static str],
    pub retry_policy: RetryPolicy,
    pub handle: Handler,
}

/// The projections `sync_tick` registers, in its order.
pub fn builtin() -> Vec<Projection> {
    vec![
        Projection {
            name: "work_order_projection",
            consumed_event_types: &[
                "work_order.created",
                "work_order.started",
                "work_order.review_requested",
                "work_order.pushed",
                "work_order.ci_failed",
                "work_order.blocked",
                "work_order.unblocked",
                "work_order.reopened",
                "work_order.closed",
                "work_order.cancelled",
                "work_order.deleted",
                "work_order.reordered",
                "work_order.dependency_added",
                "work_order.dependency_removed",
            ],
            source: Source::Business,
            target_tables: &["work_order_dependencies", "business_work_orders"],
            retry_policy: RetryPolicy::DEFAULT,
            handle: projection::apply_event_at,
        },
        Projection {
            name: "task_projection",
            consumed_event_types: &[
                "task.created",
                "task.started",
                "task.completed",
                "task.cancelled",
                "task.deleted",
                "task.ac_repointed",
            ],
            source: Source::Business,
            target_tables: &["business_tasks"],
            retry_policy: RetryPolicy::DEFAULT,
            handle: task::apply_event_at,
        },
        Projection {
            name: "milestone_projection",
            consumed_event_types: &[
                "milestone.created",
                "milestone.completed",
                "milestone.deleted",
            ],
            source: Source::Business,
            target_tables: &["business_milestones"],
            retry_policy: RetryPolicy::DEFAULT,
            handle: milestone::apply_event_at,
        },
        Projection {
            name: "project_projection",
            consumed_event_types: &[
                "project.created",
                "project.activated",
                "project.deactivated",
                "project.deleted",
                "project.client_assigned",
            ],
            source: Source::Business,
            target_tables: &["business_projects"],
            retry_policy: RetryPolicy::DEFAULT,
            handle: project::apply_event_at,
        },
        Projection {
            name: "client_projection",
            consumed_event_types: &["client.created", "client.archived", "client.deleted"],
            source: Source::Business,
            target_tables: &["business_clients"],
            retry_policy: RetryPolicy::DEFAULT,
            handle: client::apply_event_at,
        },
        Projection {
            name: "design_brief_projection",
            consumed_event_types: &[
                "design_brief.created",
                "design_brief.updated",
                "design_brief.locked",
                "design_brief.deleted",
            ],
            source: Source::Business,
            target_tables: &["business_design_briefs"],
            retry_policy: RetryPolicy::DEFAULT,
            handle: design_brief::apply_event_at,
        },
    ]
}
