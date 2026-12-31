//! Rust port of the installed-runtime commands of `ds` that need no Python.
//!
//! Today: `ds backup`, `ds restore-check` and `ds restore` ([`backup`]), `ds update` and `ds repair`
//! over the installed-version marker ([`runtime`]), the file-reading checks of `ds doctor`
//! ([`doctor`]), the activation step of `ds self-install` ([`app`]), with the Python
//! `Path.resolve()` they print paths through ([`pypath`]) and the `json.dumps(indent=2,
//! sort_keys=True)` they print documents with ([`pyfmt`]). The Python reference is
//! `core/installed_productization_backup.py`; `tests/golden/` holds answers recorded from it
//! (`rust/tools/regen-golden.sh`).

pub mod app;
pub mod backup;
pub mod doctor;
pub mod pyfmt;
pub mod pypath;
pub mod runtime;
pub mod studio_hook;

pub use backup::{
    backup_runtime, restore_runtime, restore_runtime_check, Clock, Declined, Failed, Unanswered,
};
pub use pyfmt::dumps_sorted;
