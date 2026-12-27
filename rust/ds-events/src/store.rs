//! `EventStore.write_event`: the validation gate in front of the dual-canonical writer
//! (`core/event_store/event_store.py`).
//!
//! An invalid event is never persisted. Unless it is itself an `event.validation.failed` event
//! (the recursion guard), a failure event naming the rejected type and its errors is written
//! instead, unvalidated. The reader half of the store is `crate::reader`.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use crate::error::Result;
use crate::validator::Validator;
use crate::writer::{utc_isoformat_now, write_dual_canonical_at};

const FAILURE_TYPE: &str = "event.validation.failed";

pub struct EventStore {
    db_path: PathBuf,
    validator: Validator,
    emit_validation_failures: bool,
}

impl EventStore {
    pub fn new(db_path: &Path, validator: Validator, emit_validation_failures: bool) -> Self {
        EventStore {
            db_path: db_path.to_path_buf(),
            validator,
            emit_validation_failures,
        }
    }

    /// `true` when the event was written, `false` when validation refused it.
    pub fn write_event(&self, event: &Value) -> Result<bool> {
        self.write_event_at(
            event,
            &utc_isoformat_now(),
            &uuid::Uuid::new_v4().to_string(),
        )
    }

    /// As `write_event`, with the clock and the failure event's id given (tests pin them).
    pub fn write_event_at(&self, event: &Value, now: &str, failure_event_id: &str) -> Result<bool> {
        let verdict = self.validator.validate(event)?;
        if !verdict.is_valid {
            let is_failure_event =
                event.get("event_type").and_then(Value::as_str) == Some(FAILURE_TYPE);
            if self.emit_validation_failures && !is_failure_event {
                let failure = json!({
                    "event_id": failure_event_id,
                    "event_type": FAILURE_TYPE,
                    "timestamp": now.replace("+00:00", "Z"),
                    // `event.get("trace", {})`: an absent key is {}, a present null stays null.
                    "trace": event.get("trace").cloned().unwrap_or_else(|| json!({})),
                    "severity": "high",
                    "payload": {
                        // `event.get("event_type", "UNKNOWN")`
                        "invalid_event_type": event.get("event_type").cloned()
                            .unwrap_or_else(|| json!("UNKNOWN")),
                        "errors": verdict.errors,
                    },
                });
                write_dual_canonical_at(&failure, &self.db_path, now)?;
            }
            return Ok(false);
        }
        write_dual_canonical_at(event, &self.db_path, now)?;
        Ok(true)
    }
}
