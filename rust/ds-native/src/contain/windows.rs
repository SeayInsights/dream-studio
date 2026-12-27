//! Windows containment: the child starts suspended, joins a Job Object that kills its whole tree
//! when the job closes, and is only then resumed, so it cannot start a grandchild first.

use std::io;
use std::os::windows::io::AsRawHandle;
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, ExitStatus};

use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, INVALID_HANDLE_VALUE};
use windows_sys::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
};
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, TerminateJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOB_OBJECT_LIMIT_PROCESS_MEMORY,
};
use windows_sys::Win32::System::Threading::{
    OpenThread, ResumeThread, CREATE_NEW_PROCESS_GROUP, CREATE_SUSPENDED, THREAD_SUSPEND_RESUME,
};

use super::Limits;

pub struct Contained {
    pub child: Child,
    job: HANDLE,
}

impl Drop for Contained {
    fn drop(&mut self) {
        // KILL_ON_JOB_CLOSE: closing the last handle ends every process still in the job.
        unsafe { CloseHandle(self.job) };
    }
}

fn last_error() -> io::Error {
    io::Error::last_os_error()
}

fn new_job(memory: Option<u64>) -> io::Result<HANDLE> {
    unsafe {
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return Err(last_error());
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if let Some(bytes) = memory {
            info.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY;
            info.ProcessMemoryLimit = bytes as usize;
        }
        let ok = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const _,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        );
        if ok == 0 {
            let err = last_error();
            CloseHandle(job);
            return Err(err);
        }
        Ok(job)
    }
}

/// Resume every thread of `pid` (a freshly created suspended process has exactly one).
fn resume(pid: u32) -> io::Result<()> {
    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
        if snapshot == INVALID_HANDLE_VALUE {
            return Err(last_error());
        }
        let mut entry: THREADENTRY32 = std::mem::zeroed();
        entry.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
        let mut resumed = false;
        let mut more = Thread32First(snapshot, &mut entry) != 0;
        while more {
            if entry.th32OwnerProcessID == pid {
                let thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                if !thread.is_null() {
                    if ResumeThread(thread) != u32::MAX {
                        resumed = true;
                    }
                    CloseHandle(thread);
                }
            }
            more = Thread32Next(snapshot, &mut entry) != 0;
        }
        CloseHandle(snapshot);
        if resumed {
            Ok(())
        } else {
            Err(io::Error::other(
                "no thread of the new process could be resumed",
            ))
        }
    }
}

pub fn spawn(mut command: Command, limits: &Limits) -> io::Result<Contained> {
    let job = new_job(limits.memory_bytes)?;
    command.creation_flags(CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP);
    let child = match command.spawn() {
        Ok(c) => c,
        Err(e) => {
            unsafe { CloseHandle(job) };
            return Err(e);
        }
    };
    let mut contained = Contained { child, job };
    let assigned =
        unsafe { AssignProcessToJobObject(job, contained.child.as_raw_handle() as HANDLE) };
    if assigned == 0 {
        let err = last_error();
        let _ = contained.child.kill();
        return Err(err);
    }
    if let Err(e) = resume(contained.child.id()) {
        let _ = contained.child.kill();
        return Err(e);
    }
    Ok(contained)
}

impl Contained {
    pub fn kill_tree(&mut self) {
        unsafe { TerminateJobObject(self.job, 1) };
    }
}

pub fn signal_of(_status: &ExitStatus) -> Option<i32> {
    None
}
