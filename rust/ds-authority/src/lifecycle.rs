//! The work-order status vocabulary and transition table.
//!
//! A port of `core/work_orders/task_status.py` (`WORK_ORDER_TRANSITIONS`,
//! `TERMINAL_WORK_ORDER_STATUSES`, `WORK_ORDER_EVENT_STATUS`, `transition_refusal`) and of
//! the priority vocabulary in `core/work_orders/models.py`. The parity test compares every
//! (current, target) pair, including the refusal sentence, against the Python functions.

/// Where a work order may go next. Phases run created -> in_progress -> in_review -> pushed
/// -> ci_issues -> closed; only ci_issues may be skipped; nothing steps back.
pub const WORK_ORDER_TRANSITIONS: &[(&str, &[&str])] = &[
    ("created", &["in_progress"]),
    ("in_progress", &["in_review"]),
    ("in_review", &["pushed"]),
    ("pushed", &["ci_issues", "closed"]),
    ("ci_issues", &["closed"]),
    ("closed", &[]),
    ("blocked", &[]),
    ("cancelled", &[]),
    ("deleted", &[]),
];

/// Statuses that mean the work is finished and will not resume.
pub const TERMINAL_WORK_ORDER_STATUSES: &[&str] = &["closed", "cancelled", "deleted"];

/// The priority levels the column's CHECK accepts, and the default.
pub const WORK_ORDER_PRIORITIES: &[&str] = &["blocker", "defect", "normal", "backlog"];
pub const DEFAULT_WORK_ORDER_PRIORITY: &str = "normal";

/// The status a replay lands on when a work-order event is handled; `None` for an event
/// the projection does not consume.
pub fn status_for_event(event_type: &str) -> Option<&'static str> {
    Some(match event_type {
        "work_order.created" => "created",
        "work_order.started" | "work_order.unblocked" | "work_order.reopened" => "in_progress",
        "work_order.review_requested" => "in_review",
        "work_order.pushed" => "pushed",
        "work_order.ci_failed" => "ci_issues",
        "work_order.blocked" => "blocked",
        "work_order.closed" => "closed",
        "work_order.cancelled" => "cancelled",
        "work_order.deleted" => "deleted",
        _ => return None,
    })
}

fn moves_from(status: &str) -> &'static [&'static str] {
    WORK_ORDER_TRANSITIONS
        .iter()
        .find(|(s, _)| *s == status)
        .map(|(_, m)| *m)
        .unwrap_or(&[])
}

/// The phases a work order can be blocked from, and so unblocked back to: every status the
/// table lets move on. Derived, so it cannot drift from the table.
pub fn blockable_statuses() -> impl Iterator<Item = &'static str> {
    WORK_ORDER_TRANSITIONS
        .iter()
        .filter(|(_, m)| !m.is_empty())
        .map(|(s, _)| *s)
}

pub fn is_blockable(status: &str) -> bool {
    blockable_statuses().any(|s| s == status)
}

/// Why `current -> target` is not allowed, or `None` when it is. Byte-for-byte the sentence
/// Python says.
pub fn transition_refusal(
    work_order_id: &str,
    current: Option<&str>,
    target: &str,
) -> Option<String> {
    let cur = current.unwrap_or("");
    let allowed = moves_from(cur);
    if allowed.contains(&target) {
        return None;
    }
    if TERMINAL_WORK_ORDER_STATUSES.contains(&cur) {
        return Some(format!(
            "Work order {work_order_id} is {cur}, which is terminal. Reopen it if the work is \
             genuinely resuming; that is recorded as work_order.reopened."
        ));
    }
    if cur == "blocked" {
        return Some(format!(
            "Work order {work_order_id} is blocked. Unblock it first."
        ));
    }
    let nxt = if allowed.is_empty() {
        "nowhere".to_string()
    } else {
        allowed.join(" or ")
    };
    // Python prints `None` for an absent current status; mirror it.
    let shown = current.unwrap_or("None");
    Some(format!(
        "Work order {work_order_id} is {shown} and cannot move to {target}: phases run created \
         -> in_progress -> in_review -> pushed -> ci_issues -> closed, only ci_issues may be \
         skipped, and from {shown} the next is {nxt}."
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_chain_allows_only_the_next_phase() {
        assert!(transition_refusal("w", Some("created"), "in_progress").is_none());
        assert!(transition_refusal("w", Some("pushed"), "closed").is_none());
        assert!(transition_refusal("w", Some("created"), "closed").is_some());
        assert!(transition_refusal("w", Some("in_review"), "in_progress").is_some());
    }

    #[test]
    fn blockable_phases_are_the_ones_that_can_move_on() {
        let got: Vec<_> = blockable_statuses().collect();
        assert_eq!(
            got,
            ["created", "in_progress", "in_review", "pushed", "ci_issues"]
        );
    }

    #[test]
    fn terminal_and_blocked_get_their_own_sentences() {
        let t = transition_refusal("w", Some("closed"), "created").unwrap();
        assert!(t.contains("terminal"));
        let b = transition_refusal("w", Some("blocked"), "created").unwrap();
        assert!(b.contains("Unblock"));
    }
}
