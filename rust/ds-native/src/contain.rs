//! Contained execution: a command, its output, a time limit, a memory limit, and no survivors.

use std::io::{self, Read};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(unix)]
mod unix;
#[cfg(windows)]
mod windows;

#[cfg(unix)]
use unix as sys;
#[cfg(windows)]
use windows as sys;

/// What a contained run is allowed.
#[derive(Clone, Debug)]
pub struct Limits {
    /// Wall-clock time after which the whole process tree is killed.
    pub timeout: Duration,
    /// Address-space (Unix) or per-process committed-memory (Windows) ceiling, in bytes. Not
    /// enforced on macOS, whose kernel ignores `RLIMIT_AS`.
    pub memory_bytes: Option<u64>,
    /// Bytes of each of stdout and stderr kept; the rest is read and dropped so the child never
    /// blocks on a full pipe.
    pub max_output_bytes: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Limits {
            timeout: Duration::from_secs(60),
            memory_bytes: None,
            max_output_bytes: 1 << 20,
        }
    }
}

/// How a contained run ended.
#[derive(Debug)]
pub struct Outcome {
    /// The exit code; `None` when the process was killed (by the timeout or by a signal).
    pub exit_code: Option<i32>,
    /// On Unix, the signal that ended it.
    pub signal: Option<i32>,
    pub timed_out: bool,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
    pub elapsed: Duration,
}

/// Read a pipe to its end, keeping at most `cap` bytes.
fn drain(mut pipe: impl Read + Send + 'static, cap: usize) -> thread::JoinHandle<Vec<u8>> {
    thread::spawn(move || {
        let mut kept = Vec::new();
        let mut buf = [0u8; 8192];
        loop {
            match pipe.read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(n) => {
                    let room = cap.saturating_sub(kept.len());
                    kept.extend_from_slice(&buf[..n.min(room)]);
                }
            }
        }
        kept
    })
}

/// Run `command` to completion or until `limits.timeout`, killing everything it started.
///
/// Standard input is closed. The command's own `stdin`/`stdout`/`stderr` settings are replaced.
pub fn run(command: Command, limits: &Limits) -> io::Result<Outcome> {
    run_with(command, limits, false)
}

/// [`run`] with the command's standard error on the same pipe as its standard output, so the
/// two arrive interleaved in the order the command wrote them (what Python's
/// `stderr=subprocess.STDOUT` does). `Outcome::stdout` holds all of it and `Outcome::stderr` is
/// empty. `limits.max_output_bytes` bounds the one stream.
pub fn run_merged(command: Command, limits: &Limits) -> io::Result<Outcome> {
    run_with(command, limits, true)
}

fn run_with(mut command: Command, limits: &Limits, merged: bool) -> io::Result<Outcome> {
    command.stdin(Stdio::null());
    let mut merged_reader = None;
    if merged {
        let (reader, writer) = io::pipe()?;
        command.stdout(writer.try_clone()?).stderr(writer);
        merged_reader = Some(reader);
    } else {
        command.stdout(Stdio::piped()).stderr(Stdio::piped());
    }
    let started = Instant::now();
    // `command` is consumed here, so the parent's copies of the write ends close once the child
    // has its own: the reader sees the end of the stream when the child tree is gone.
    let mut contained = sys::spawn(command, limits)?;
    let (stdout, stderr) = match merged_reader {
        Some(reader) => (drain(reader, limits.max_output_bytes), None),
        None => (
            drain(
                contained.child.stdout.take().expect("piped"),
                limits.max_output_bytes,
            ),
            Some(drain(
                contained.child.stderr.take().expect("piped"),
                limits.max_output_bytes,
            )),
        ),
    };

    let mut timed_out = false;
    let status = loop {
        if let Some(status) = contained.child.try_wait()? {
            break status;
        }
        if started.elapsed() >= limits.timeout {
            timed_out = true;
            contained.kill_tree();
            break contained.child.wait()?;
        }
        thread::sleep(Duration::from_millis(5));
    };
    // Whatever the child left running (a grandchild that outlived it) goes too, and with it the
    // write ends of the pipes, so the readers finish.
    contained.kill_tree();
    let outcome = Outcome {
        exit_code: status.code(),
        signal: sys::signal_of(&status),
        timed_out,
        stdout: stdout.join().unwrap_or_default(),
        stderr: stderr
            .map(|h| h.join().unwrap_or_default())
            .unwrap_or_default(),
        elapsed: started.elapsed(),
    };
    Ok(outcome)
}
