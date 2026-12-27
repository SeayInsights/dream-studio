//! Unix containment: a session of its own, resource limits set before `exec`, and a group kill.

use std::io;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::process::{Child, Command, ExitStatus};

use super::Limits;

pub struct Contained {
    pub child: Child,
    /// The process group, which is the child's pid because it called `setsid`.
    group: i32,
}

pub fn spawn(mut command: Command, limits: &Limits) -> io::Result<Contained> {
    let memory = limits.memory_bytes;
    // SAFETY: only async-signal-safe calls (`setsid`, `setrlimit`) run between fork and exec.
    unsafe {
        command.pre_exec(move || {
            if libc::setsid() == -1 {
                return Err(io::Error::last_os_error());
            }
            #[cfg(not(target_os = "macos"))]
            if let Some(bytes) = memory {
                let limit = libc::rlimit {
                    rlim_cur: bytes as libc::rlim_t,
                    rlim_max: bytes as libc::rlim_t,
                };
                if libc::setrlimit(libc::RLIMIT_AS, &limit) == -1 {
                    return Err(io::Error::last_os_error());
                }
            }
            #[cfg(target_os = "macos")]
            let _ = memory;
            Ok(())
        });
    }
    let child = command.spawn()?;
    let group = child.id() as i32;
    Ok(Contained { child, group })
}

impl Contained {
    /// SIGKILL to the whole process group; a group with no members is not an error.
    pub fn kill_tree(&mut self) {
        // SAFETY: `killpg` takes a plain integer and signal.
        unsafe {
            libc::killpg(self.group, libc::SIGKILL);
        }
    }
}

pub fn signal_of(status: &ExitStatus) -> Option<i32> {
    status.signal()
}
