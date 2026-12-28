//! A forward proxy that decides what a contained process may reach and records every attempt.
//!
//! The process is given this proxy as `HTTP_PROXY` / `HTTPS_PROXY` and nothing else to reach the
//! network with. A request is allowed only when its host is on the allow list, its port is on the
//! port list and the address the host resolves to is public; each attempt, allowed or refused, is
//! one line of the trace.
//!
//! * `CONNECT host:port` (HTTPS) is a blind tunnel: the trace has the host, the port and the
//!   bytes each way, never the content, because nothing is decrypted.
//! * `METHOD http://host/path` is forwarded: the trace has the method, host, path (without the
//!   query) and the status line. Request bodies must carry `Content-Length`.
//! * No header value and no query string is ever written to the trace, so a token in either does
//!   not end up in the evidence.
//!
//! The proxy connects to the address it checked, not to the name again, so a name that resolves
//! differently the second time cannot reach an address the check refused.

use std::collections::BTreeSet;
use std::fs::OpenOptions;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream, ToSocketAddrs};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

/// The most a request line and headers may occupy.
const MAX_HEAD: usize = 16 * 1024;

#[derive(Clone, Debug)]
pub struct Config {
    /// The address the proxy listens on. Loopback unless a sidecar must be reachable from another network
    /// namespace (a container on an internal network); the port is always chosen by the system.
    pub bind: IpAddr,
    /// Hosts that may be reached: `example.com`, or `*.example.com` for any subdomain of it (not
    /// the bare domain). A literal IP address must be listed as that address.
    pub allow: Vec<String>,
    /// Ports that may be reached. A request to another port is refused.
    pub ports: Vec<u16>,
    /// Also reach loopback, private, link-local and other non-public addresses. Off unless a test
    /// or a local service needs it.
    pub allow_private: bool,
    /// Connections served at once; one more is refused with 503.
    pub max_connections: usize,
    /// A connection that moves no data for this long is closed.
    pub idle: Duration,
    /// Where the trace is appended, one JSON object per line.
    pub trace: Option<PathBuf>,
}

impl Default for Config {
    fn default() -> Self {
        Config {
            bind: IpAddr::V4(Ipv4Addr::LOCALHOST),
            allow: Vec::new(),
            ports: vec![80, 443],
            allow_private: false,
            max_connections: 64,
            idle: Duration::from_secs(30),
            trace: None,
        }
    }
}

#[derive(Debug, thiserror::Error)]
pub enum EgressError {
    #[error(
        "the allow list is empty: an empty list would refuse everything, and `*` is not accepted"
    )]
    NothingAllowed,
    #[error("{0:?} is not an allowed host pattern: use a name, `*.name` or an address")]
    BadPattern(String),
    #[error("{0}")]
    Io(#[from] io::Error),
}

/// One attempt, as written to the trace.
#[derive(Clone, Debug, PartialEq)]
pub struct Entry {
    /// `connect` for a tunnel, `http` for a forwarded request.
    pub kind: &'static str,
    pub host: String,
    pub port: u16,
    pub method: Option<String>,
    /// The path without its query.
    pub path: Option<String>,
    /// The status the origin answered, for a forwarded request.
    pub status: Option<u16>,
    pub allowed: bool,
    /// Why it was refused.
    pub reason: Option<String>,
    pub bytes_up: u64,
    pub bytes_down: u64,
}

impl Entry {
    fn refused(kind: &'static str, host: &str, port: u16, reason: &str) -> Entry {
        Entry {
            kind,
            host: host.to_string(),
            port,
            method: None,
            path: None,
            status: None,
            allowed: false,
            reason: Some(reason.to_string()),
            bytes_up: 0,
            bytes_down: 0,
        }
    }

    fn to_value(&self, ts: f64) -> Value {
        json!({
            "ts": ts, "kind": self.kind, "host": self.host, "port": self.port,
            "method": self.method, "path": self.path, "status": self.status,
            "allowed": self.allowed, "reason": self.reason,
            "bytes_up": self.bytes_up, "bytes_down": self.bytes_down,
        })
    }
}

struct Shared {
    config: Config,
    entries: Mutex<Vec<Entry>>,
    live: AtomicUsize,
}

impl Shared {
    fn record(&self, entry: Entry) {
        if let Some(path) = &self.config.trace {
            let ts = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map_or(0.0, |d| d.as_secs_f64());
            if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
                let _ = writeln!(f, "{}", entry.to_value(ts));
            }
        }
        self.entries.lock().unwrap().push(entry);
    }
}

/// A running proxy. Dropping it stops it.
pub struct Proxy {
    addr: SocketAddr,
    stop: Arc<AtomicBool>,
    shared: Arc<Shared>,
    accept: Option<JoinHandle<()>>,
}

fn validate(config: &Config) -> Result<(), EgressError> {
    if config.allow.is_empty() {
        return Err(EgressError::NothingAllowed);
    }
    for pattern in &config.allow {
        let body = pattern.strip_prefix("*.").unwrap_or(pattern);
        let is_name = !body.is_empty() && !body.contains(['*', '/', ':']);
        let ok = is_name || body.parse::<IpAddr>().is_ok();
        if !ok {
            return Err(EgressError::BadPattern(pattern.clone()));
        }
    }
    Ok(())
}

impl Proxy {
    /// Listen on a free port of `config.bind` (loopback by default).
    pub fn start(config: Config) -> Result<Proxy, EgressError> {
        validate(&config)?;
        let listener = TcpListener::bind((config.bind, 0))?;
        let addr = listener.local_addr()?;
        let stop = Arc::new(AtomicBool::new(false));
        let shared = Arc::new(Shared {
            config,
            entries: Mutex::new(Vec::new()),
            live: AtomicUsize::new(0),
        });
        let accept = {
            let (stop, shared) = (stop.clone(), shared.clone());
            std::thread::spawn(move || {
                for conn in listener.incoming() {
                    if stop.load(Ordering::SeqCst) {
                        break;
                    }
                    let Ok(conn) = conn else { continue };
                    if shared.live.fetch_add(1, Ordering::SeqCst) >= shared.config.max_connections {
                        shared.live.fetch_sub(1, Ordering::SeqCst);
                        let _ = respond(&conn, 503, "too many connections");
                        continue;
                    }
                    let shared = shared.clone();
                    std::thread::spawn(move || {
                        let _ = serve(&conn, &shared);
                        shared.live.fetch_sub(1, Ordering::SeqCst);
                    });
                }
            })
        };
        Ok(Proxy {
            addr,
            stop,
            shared,
            accept: Some(accept),
        })
    }

    pub fn addr(&self) -> SocketAddr {
        self.addr
    }

    /// Every attempt so far, in the order they finished.
    pub fn trace(&self) -> Vec<Entry> {
        self.shared.entries.lock().unwrap().clone()
    }

    /// Stop accepting. Connections already open run to their end.
    pub fn stop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        // `accept` blocks; a connection from here wakes it so it sees the flag. An unspecified bind
        // address (0.0.0.0, ::) is not one to connect to, so the wake-up goes to loopback.
        let wake = if self.addr.ip().is_unspecified() {
            let ip: IpAddr = match self.addr.ip() {
                IpAddr::V4(_) => Ipv4Addr::LOCALHOST.into(),
                IpAddr::V6(_) => Ipv6Addr::LOCALHOST.into(),
            };
            SocketAddr::new(ip, self.addr.port())
        } else {
            self.addr
        };
        let _ = TcpStream::connect(wake);
        if let Some(handle) = self.accept.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for Proxy {
    fn drop(&mut self) {
        self.stop();
    }
}

// ---- policy ---------------------------------------------------------------------------------------

/// Does `host` match an allow-list pattern.
pub fn host_allowed(allow: &[String], host: &str) -> bool {
    let host = host.trim_end_matches('.').to_ascii_lowercase();
    allow.iter().any(|p| {
        let p = p.trim_end_matches('.').to_ascii_lowercase();
        match p.strip_prefix("*.") {
            Some(suffix) => host
                .strip_suffix(suffix)
                .is_some_and(|rest| rest.ends_with('.') && rest.len() > 1),
            None => host == p,
        }
    })
}

fn is_public(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v) => is_public_v4(v),
        IpAddr::V6(v) => match v.to_ipv4_mapped() {
            Some(m) => is_public_v4(m),
            None => is_public_v6(v),
        },
    }
}

fn is_public_v4(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    !(ip.is_loopback()
        || ip.is_private()
        || ip.is_link_local()
        || ip.is_multicast()
        || o[0] == 0
        || (o[0] == 100 && (o[1] & 0xc0) == 64) // 100.64.0.0/10, carrier-grade NAT
        || (o[0] == 192 && o[1] == 0 && o[2] == 0) // 192.0.0.0/24
        || (o[0] == 198 && (o[1] & 0xfe) == 18) // 198.18.0.0/15, benchmarking
        || o[0] >= 240)
}

fn is_public_v6(ip: Ipv6Addr) -> bool {
    let s = ip.segments();
    !(ip.is_loopback()
        || ip.is_unspecified()
        || ip.is_multicast()
        || (s[0] & 0xfe00) == 0xfc00 // unique local
        || (s[0] & 0xffc0) == 0xfe80) // link-local
}

/// Check `host:port` against the policy and connect to the address that passed.
fn open_upstream(shared: &Shared, host: &str, port: u16) -> Result<TcpStream, &'static str> {
    let config = &shared.config;
    if !host_allowed(&config.allow, host) {
        return Err("host not allowed");
    }
    if !config.ports.contains(&port) {
        return Err("port not allowed");
    }
    let addrs: Vec<SocketAddr> = (host, port)
        .to_socket_addrs()
        .map_err(|_| "host did not resolve")?
        .collect();
    let mut refused_private = false;
    for addr in addrs {
        if !config.allow_private && !is_public(addr.ip()) {
            refused_private = true;
            continue;
        }
        if let Ok(s) = TcpStream::connect_timeout(&addr, config.idle) {
            let _ = s.set_read_timeout(Some(config.idle));
            let _ = s.set_write_timeout(Some(config.idle));
            return Ok(s);
        }
    }
    Err(if refused_private {
        "address is not public"
    } else {
        "could not connect"
    })
}

// ---- one client connection ----------------------------------------------------------------------

fn respond(mut conn: &TcpStream, status: u16, why: &str) -> io::Result<()> {
    let reason = match status {
        200 => "Connection Established",
        400 => "Bad Request",
        403 => "Forbidden",
        431 => "Request Header Fields Too Large",
        501 => "Not Implemented",
        502 => "Bad Gateway",
        _ => "Service Unavailable",
    };
    write!(
        conn,
        "HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{why}",
        why.len()
    )
}

/// The head of a request: the bytes up to and including the blank line, without reading past it.
fn read_head(reader: &mut BufReader<&TcpStream>) -> Result<Vec<u8>, u16> {
    let mut head = Vec::new();
    loop {
        let mut line = Vec::new();
        match reader.read_until(b'\n', &mut line) {
            Ok(0) | Err(_) => return Err(400),
            Ok(_) => {}
        }
        head.extend_from_slice(&line);
        if head.len() > MAX_HEAD {
            return Err(431);
        }
        if line == b"\r\n" {
            return Ok(head);
        }
    }
}

struct Request {
    method: String,
    target: String,
    version: String,
    headers: Vec<(String, String)>,
}

fn parse_head(head: &[u8]) -> Option<Request> {
    let text = std::str::from_utf8(head).ok()?;
    let mut lines = text.split('\n').map(|l| l.trim_end_matches('\r'));
    let mut first = lines.next()?.split(' ');
    let (method, target, version) = (first.next()?, first.next()?, first.next()?);
    if !version.starts_with("HTTP/1.") || first.next().is_some() {
        return None;
    }
    let mut headers = Vec::new();
    for line in lines.take_while(|l| !l.is_empty()) {
        let (k, v) = line.split_once(':')?;
        headers.push((k.trim().to_string(), v.trim().to_string()));
    }
    Some(Request {
        method: method.to_string(),
        target: target.to_string(),
        version: version.to_string(),
        headers,
    })
}

fn split_authority(authority: &str, default_port: u16) -> Option<(String, u16)> {
    if let Some(rest) = authority.strip_prefix('[') {
        let (host, tail) = rest.split_once(']')?;
        let port = match tail.strip_prefix(':') {
            Some(p) => p.parse().ok()?,
            None if tail.is_empty() => default_port,
            None => return None,
        };
        return Some((host.to_string(), port));
    }
    match authority.rsplit_once(':') {
        Some((h, p)) if !h.contains(':') => Some((h.to_string(), p.parse().ok()?)),
        Some(_) => None,
        None => Some((authority.to_string(), default_port)),
    }
    .filter(|(h, _)| !h.is_empty())
}

fn serve(conn: &TcpStream, shared: &Shared) -> io::Result<()> {
    conn.set_read_timeout(Some(shared.config.idle))?;
    conn.set_write_timeout(Some(shared.config.idle))?;
    let mut reader = BufReader::new(conn);
    let head = match read_head(&mut reader) {
        Ok(h) => h,
        Err(code) => return respond(conn, code, "bad request head"),
    };
    let Some(req) = parse_head(&head) else {
        return respond(conn, 400, "bad request");
    };
    if req.method.eq_ignore_ascii_case("CONNECT") {
        tunnel(conn, reader, shared, &req)
    } else {
        forward(conn, reader, shared, &req)
    }
}

fn tunnel(
    conn: &TcpStream,
    reader: BufReader<&TcpStream>,
    shared: &Shared,
    req: &Request,
) -> io::Result<()> {
    let Some((host, port)) = split_authority(&req.target, 443) else {
        return respond(conn, 400, "bad CONNECT target");
    };
    let upstream = match open_upstream(shared, &host, port) {
        Ok(u) => u,
        Err(reason) => {
            shared.record(Entry::refused("connect", &host, port, reason));
            return respond(conn, 403, reason);
        }
    };
    (&*conn).write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")?;
    // Bytes the client sent after the CONNECT head belong to the tunnel.
    let buffered = reader.buffer().to_vec();
    let mut up_stream = upstream.try_clone()?;
    up_stream.write_all(&buffered)?;
    let (mut client_r, mut up_w) = (conn.try_clone()?, upstream.try_clone()?);
    let sent = std::thread::spawn(move || {
        let n = io::copy(&mut client_r, &mut up_w).unwrap_or(0);
        let _ = up_w.shutdown(std::net::Shutdown::Write);
        n
    });
    let (mut up_r, mut client_w) = (upstream, conn.try_clone()?);
    let down = io::copy(&mut up_r, &mut client_w).unwrap_or(0);
    let _ = client_w.shutdown(std::net::Shutdown::Write);
    let up = sent.join().unwrap_or(0) + buffered.len() as u64;
    shared.record(Entry {
        kind: "connect",
        host,
        port,
        method: None,
        path: None,
        status: None,
        allowed: true,
        reason: None,
        bytes_up: up,
        bytes_down: down,
    });
    Ok(())
}

const HOP_BY_HOP: [&str; 8] = [
    "connection",
    "proxy-connection",
    "proxy-authorization",
    "proxy-authenticate",
    "keep-alive",
    "te",
    "trailer",
    "upgrade",
];

fn forward(
    conn: &TcpStream,
    mut reader: BufReader<&TcpStream>,
    shared: &Shared,
    req: &Request,
) -> io::Result<()> {
    let Some(rest) = req
        .target
        .strip_prefix("http://")
        .or_else(|| req.target.strip_prefix("HTTP://"))
    else {
        return respond(
            conn,
            400,
            "a proxy request needs an absolute http:// target",
        );
    };
    let (authority, path_and_query) = match rest.find(['/', '?']) {
        Some(i) if rest.as_bytes()[i] == b'/' => (&rest[..i], rest[i..].to_string()),
        Some(i) => (&rest[..i], format!("/{}", &rest[i..])),
        None => (rest, "/".to_string()),
    };
    let Some((host, port)) = split_authority(authority, 80) else {
        return respond(conn, 400, "bad target");
    };
    let path = path_and_query
        .split(['?', '#'])
        .next()
        .unwrap_or("/")
        .to_string();
    let refuse = |reason: &str| {
        let mut e = Entry::refused("http", &host, port, reason);
        e.method = Some(req.method.clone());
        e.path = Some(path.clone());
        shared.record(e);
        respond(conn, 403, reason)
    };
    let lower = |k: &str| k.to_ascii_lowercase();
    if req
        .headers
        .iter()
        .any(|(k, _)| lower(k) == "transfer-encoding")
    {
        return respond(conn, 501, "chunked request bodies are not supported");
    }
    let length: u64 = match req
        .headers
        .iter()
        .find(|(k, _)| lower(k) == "content-length")
    {
        Some((_, v)) => match v.parse() {
            Ok(n) => n,
            Err(_) => return respond(conn, 400, "bad Content-Length"),
        },
        None => 0,
    };
    let mut upstream = match open_upstream(shared, &host, port) {
        Ok(u) => u,
        Err(reason) => return refuse(reason),
    };

    let named: BTreeSet<String> = req
        .headers
        .iter()
        .filter(|(k, v)| lower(k) == "connection" && !v.is_empty())
        .flat_map(|(_, v)| v.split(',').map(|t| t.trim().to_ascii_lowercase()))
        .collect();
    let mut out = format!(
        "{} {} {}\r\nHost: {}\r\n",
        req.method, path_and_query, req.version, authority
    );
    for (k, v) in &req.headers {
        let key = lower(k);
        if key == "host" || HOP_BY_HOP.contains(&key.as_str()) || named.contains(&key) {
            continue;
        }
        out.push_str(&format!("{k}: {v}\r\n"));
    }
    out.push_str("Connection: close\r\n\r\n");
    upstream.write_all(out.as_bytes())?;
    let mut sent = 0u64;
    let mut body = (&mut reader).take(length);
    sent += io::copy(&mut body, &mut upstream)?;

    let mut upstream_reader = BufReader::new(&upstream);
    let mut status_line = Vec::new();
    upstream_reader.read_until(b'\n', &mut status_line)?;
    let status = std::str::from_utf8(&status_line)
        .ok()
        .and_then(|l| l.split(' ').nth(1))
        .and_then(|s| s.trim().parse::<u16>().ok());
    let mut down = status_line.len() as u64;
    (&*conn).write_all(&status_line)?;
    down += io::copy(&mut upstream_reader, &mut &*conn).unwrap_or(0);
    let _ = (&*conn).flush();
    shared.record(Entry {
        kind: "http",
        host,
        port,
        method: Some(req.method.clone()),
        path: Some(path),
        status,
        allowed: true,
        reason: None,
        bytes_up: sent,
        bytes_down: down,
    });
    Ok(())
}
