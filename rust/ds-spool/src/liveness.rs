//! Is a process alive, and the cleanup of `.sessions/<pid>.json` files for dead ones
//! (`spool.ingestor._pid_alive` and `_cleanup_stale_sessions`).

use std::path::Path;

use crate::layout::sessions_dir;

/// A process with this id exists. On Windows `OpenProcess` plus `GetExitCodeProcess`, because
/// signalling a pid there can terminate it; on POSIX `kill(pid, 0)`.
#[cfg(windows)]
pub fn pid_alive(pid: i64) -> bool {
    use windows_sys::Win32::Foundation::CloseHandle;
    use windows_sys::Win32::System::Threading::{
        GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };
    const STILL_ACTIVE: u32 = 259;
    let Ok(pid) = u32::try_from(pid) else {
        return false;
    };
    // SAFETY: plain Win32 calls with a handle this function opens and closes.
    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return false;
        }
        let mut code: u32 = 0;
        let ok = GetExitCodeProcess(handle, &mut code);
        CloseHandle(handle);
        ok != 0 && code == STILL_ACTIVE
    }
}

#[cfg(unix)]
pub fn pid_alive(pid: i64) -> bool {
    let Ok(pid) = libc::pid_t::try_from(pid) else {
        return true;
    };
    // SAFETY: signal 0 only checks that the process exists.
    if unsafe { libc::kill(pid, 0) } == 0 {
        return true;
    }
    // ESRCH: no such process. EPERM and anything else: it exists, or we cannot say.
    std::io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
}

/// Delete `.sessions/<pid>.json` for processes that are gone. Best effort: never fails.
pub fn cleanup_stale_sessions(root: &Path) {
    let dir = sessions_dir(root);
    let Ok(entries) = std::fs::read_dir(&dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("json") {
            continue;
        }
        let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
            continue;
        };
        let Ok(pid) = stem.parse::<i64>() else {
            continue;
        };
        if !pid_alive(pid) {
            let _ = std::fs::remove_file(&path);
        }
    }
}
