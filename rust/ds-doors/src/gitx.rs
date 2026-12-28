//! `subprocess.run(["git", ...])` with a timeout, as the work-order bookkeeping calls it.

use std::io::Read;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Why git could not be run at all (as opposed to running and failing).
#[derive(Debug)]
pub enum Fail {
    /// `FileNotFoundError`: no `git`, or no such working directory (Python raises the same
    /// error for both).
    NotFound,
    Timeout,
    Os(String),
}

pub struct Out {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// Text-mode decoding: UTF-8 with replacement, `\r\n` read as `\n`.
fn decode(bytes: Vec<u8>) -> String {
    String::from_utf8_lossy(&bytes).replace("\r\n", "\n")
}

pub fn run(cwd: Option<&Path>, args: &[&str], timeout: Duration) -> Result<Out, Fail> {
    let mut cmd = Command::new("git");
    cmd.args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env("GIT_TERMINAL_PROMPT", "0");
    if let Some(dir) = cwd {
        cmd.current_dir(dir);
    }
    let mut child = cmd.spawn().map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            Fail::NotFound
        } else {
            Fail::Os(e.to_string())
        }
    })?;
    let mut out_pipe = child.stdout.take().expect("piped");
    let mut err_pipe = child.stderr.take().expect("piped");
    let out_reader = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = out_pipe.read_to_end(&mut b);
        b
    });
    let err_reader = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = err_pipe.read_to_end(&mut b);
        b
    });
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(Fail::Timeout);
                }
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(e) => return Err(Fail::Os(e.to_string())),
        }
    };
    Ok(Out {
        code: status.code().unwrap_or(-1),
        stdout: decode(out_reader.join().unwrap_or_default()),
        stderr: decode(err_reader.join().unwrap_or_default()),
    })
}

pub const TIMEOUT: Duration = Duration::from_secs(10);

/// `_git_head`: the HEAD sha of `repo_root` (the current directory when `None`), or the
/// reason there is none. Never fails: a work order must start whether or not its repository
/// is readable.
pub fn git_head(repo_root: Option<&Path>) -> (Option<String>, Option<String>) {
    match run(repo_root, &["rev-parse", "HEAD"], TIMEOUT) {
        Err(Fail::NotFound) => (None, Some("git not installed".into())),
        Err(Fail::Timeout) => (None, Some("git rev-parse timed out".into())),
        Err(Fail::Os(e)) => (None, Some(format!("git could not run: {e}"))),
        Ok(out) if out.code != 0 => {
            let first = out
                .stderr
                .trim()
                .lines()
                .next()
                .map(|l| l.chars().take(160).collect::<String>());
            (
                None,
                Some(first.unwrap_or_else(|| "git rev-parse failed".into())),
            )
        }
        Ok(out) => {
            let sha = out.stdout.trim().to_string();
            if sha.is_empty() {
                (
                    None,
                    Some("git rev-parse returned no sha (empty repository?)".into()),
                )
            } else {
                (Some(sha), None)
            }
        }
    }
}

/// `artifact_envelope.git_head_sha`: the HEAD sha, `None` for any failure.
pub fn head_sha(project_root: Option<&Path>) -> Option<String> {
    let root = project_root?;
    match run(Some(root), &["rev-parse", "HEAD"], TIMEOUT) {
        Ok(out) if out.code == 0 => {
            let sha = out.stdout.trim().to_string();
            (!sha.is_empty()).then_some(sha)
        }
        _ => None,
    }
}
