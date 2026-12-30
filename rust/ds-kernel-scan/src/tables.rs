//! What a call into the standard library, the C library or the Win32 API is, in the four terms of
//! `canonical/policies/kernel-dependencies.yaml`: `fs`, `net`, `process` and `unsafe`.
//!
//! A libc name is an effect (a table below), a type or a constant (`libc::pid_t`, `libc::EINTR`:
//! `_t`, `c_*`, upper case, or one of [`LIBC_TYPES`]) or harmless ([`LIBC_PURE`]); any other name
//! is refused until it is classified here, so a function the tables do not know cannot pass as a
//! type. Of `windows_sys` only the modules in [`WINDOWS_ALLOWED`] may be named, and each says what
//! it is for; a table of the dangerous ones would be missing the next one.

/// The capabilities a file can declare, in the order the policy names them.
pub const CAPABILITIES: [&str; 4] = ["fs", "net", "process", "unsafe"];

/// Crates whose items are classified by name. A glob import of one cannot be read.
pub const FFI_CRATES: [&str; 2] = ["libc", "windows_sys"];

/// Crate names that are the compiler's: not a dependency of the crate that names them.
pub const SYSTEM_CRATES: [&str; 3] = ["std", "core", "alloc"];

const LIBC_PROCESS: &str = "fork vfork execv execve execvp execvpe execl execle execlp fexecve \
    kill killpg waitpid wait waitid wait3 wait4 setsid setpgid setpgrp setuid setgid setrlimit \
    prlimit posix_spawn posix_spawnp system clone prctl ptrace exit _exit abort dlopen dlsym \
    dlclose unshare setns seteuid setegid setreuid setregid setresuid setresgid capset signal \
    sigaction raise pthread_create";

const LIBC_NET: &str = "socket socketpair connect bind listen accept accept4 send sendto sendmsg \
    recv recvfrom recvmsg shutdown getsockopt setsockopt getsockname getpeername getaddrinfo \
    gethostbyname getnameinfo sendfile getifaddrs";

const LIBC_FS: &str = "open open64 openat creat unlink unlinkat rename renameat mkdir mkdirat \
    rmdir chmod fchmod chown fchown lchown stat lstat fstat stat64 symlink symlinkat link linkat \
    readlink readlinkat truncate ftruncate opendir readdir closedir access faccessat fopen mkfifo \
    mknod realpath chdir fchdir chroot mount umount statfs statvfs utimes utimensat flock read \
    write readv writev pread pwrite close dup dup2 dup3 pipe pipe2 mmap munmap mprotect msync \
    fcntl ioctl lseek fsync fdatasync getdents getdents64 freopen fdopen fread fwrite fclose \
    tmpfile mkstemp mkdtemp getcwd fstatat statx lstat64 fstat64 rewinddir seekdir telldir umask";

/// `syscall` is every one of them: the number it is given says which.
const LIBC_ANY: &str = "syscall";

const LIBC_PURE: &str = "getpid getppid getuid geteuid getgid getegid gettid sysconf getpagesize \
    isatty getrlimit getrusage";

const LIBC_TYPES: &str = "rlimit rusage timeval timespec tm iovec pollfd sigaction sigset winsize \
    fd_set termios sockaddr sockaddr_in sockaddr_in6 sockaddr_un sockaddr_storage in_addr in6_addr";

fn listed(table: &str, name: &str) -> bool {
    table.split_whitespace().any(|n| n == name)
}

/// The capability a libc function counts as, or `None` for a name the tables do not classify as
/// one. `syscall` is handled by [`libc_is_any`].
pub fn libc_capability(name: &str) -> Option<&'static str> {
    if listed(LIBC_PROCESS, name) {
        Some("process")
    } else if listed(LIBC_NET, name) {
        Some("net")
    } else if listed(LIBC_FS, name) {
        Some("fs")
    } else {
        None
    }
}

pub fn libc_is_any(name: &str) -> bool {
    listed(LIBC_ANY, name)
}

/// Is `name` something the scan can classify: a function it knows, a harmless one, a type or a
/// constant? Anything else is refused until it is classified in this file.
pub fn libc_known(name: &str) -> bool {
    libc_capability(name).is_some()
        || libc_is_any(name)
        || listed(LIBC_PURE, name)
        || listed(LIBC_TYPES, name)
        || name.chars().next().is_some_and(|c| c.is_uppercase())
        || name.ends_with("_t")
        || name.starts_with("c_")
}

/// The parts of `windows_sys` a kernel file may name, and what each is for (`None`: nothing in the
/// four terms).
pub const WINDOWS_ALLOWED: [(&[&str], Option<&str>); 6] = [
    (&["Win32", "Foundation"], None),
    (&["Win32", "System", "Threading"], Some("process")),
    (&["Win32", "System", "JobObjects"], Some("process")),
    (
        &["Win32", "System", "Diagnostics", "ToolHelp"],
        Some("process"),
    ),
    (&["Win32", "Storage", "FileSystem"], Some("fs")),
    (&["Win32", "Networking", "WinSock"], Some("net")),
];

/// May `rest` (a path below `windows_sys`) be named? It may when it is inside an allowed module,
/// or only on the way to one (`Win32`, `Win32::System`).
pub fn windows_allowed(rest: &[String]) -> bool {
    WINDOWS_ALLOWED.iter().any(|(allowed, _)| {
        let n = rest.len().min(allowed.len());
        rest[..n]
            .iter()
            .map(String::as_str)
            .eq(allowed[..n].iter().copied())
    })
}

/// The capabilities a fully resolved external path counts as.
pub fn capabilities_of(path: &[String]) -> Vec<&'static str> {
    let (root, rest) = match path.split_first() {
        Some((root, rest)) => (root.as_str(), rest),
        None => return Vec::new(),
    };
    let mut out = Vec::new();
    match root {
        "std" => {
            if let Some(first) = rest.first() {
                if matches!(first.as_str(), "fs" | "net" | "process") {
                    out.push(capability(first));
                } else if first == "os" && rest.len() > 2 {
                    let third = rest[2].as_str();
                    if matches!(third, "fs" | "net" | "process") {
                        out.push(capability(third));
                    }
                }
            }
        }
        "libc" => {
            if let Some(name) = rest.first() {
                if libc_is_any(name) {
                    out.extend(["fs", "net", "process"]);
                } else if let Some(cap) = libc_capability(name) {
                    out.push(cap);
                }
            }
        }
        "windows_sys" => {
            for (prefix, cap) in WINDOWS_ALLOWED {
                if let Some(cap) = cap {
                    let starts = rest.len() >= prefix.len()
                        && rest[..prefix.len()]
                            .iter()
                            .map(String::as_str)
                            .eq(prefix.iter().copied());
                    if starts {
                        out.push(cap);
                    }
                }
            }
        }
        _ => {}
    }
    out
}

fn capability(name: &str) -> &'static str {
    match name {
        "fs" => "fs",
        "net" => "net",
        _ => "process",
    }
}
