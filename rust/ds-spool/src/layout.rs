//! The spool's directories (`spool/states.py`, `spool/config.py`).

use std::path::{Path, PathBuf};

use crate::error::Result;

/// Where an event file is in its life.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SpoolState {
    Spool,
    Processing,
    Processed,
    Failed,
    Archives,
}

impl SpoolState {
    pub const ALL: [SpoolState; 5] = [
        SpoolState::Spool,
        SpoolState::Processing,
        SpoolState::Processed,
        SpoolState::Failed,
        SpoolState::Archives,
    ];

    pub fn dir_name(self) -> &'static str {
        match self {
            SpoolState::Spool => "spool",
            SpoolState::Processing => "processing",
            SpoolState::Processed => "processed",
            SpoolState::Failed => "failed",
            SpoolState::Archives => "archives",
        }
    }
}

pub fn state_dir(state: SpoolState, root: &Path) -> PathBuf {
    root.join(state.dir_name())
}

pub fn sessions_dir(root: &Path) -> PathBuf {
    root.join(".sessions")
}

/// `ensure_dirs`: every state directory and `.sessions`.
pub fn ensure_dirs(root: &Path) -> Result<()> {
    for s in SpoolState::ALL {
        std::fs::create_dir_all(state_dir(s, root))?;
    }
    std::fs::create_dir_all(sessions_dir(root))?;
    Ok(())
}
