//! The egress proxy against real sockets: an origin server, an echo server and a client.

use std::io::{Read, Write};
use std::net::{IpAddr, Ipv4Addr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use ds_native::egress::{host_allowed, Config, EgressError, Entry, Proxy};

/// An origin that records what it was sent and answers one request with `body`.
struct Origin {
    port: u16,
    accepted: Arc<AtomicUsize>,
    received: Arc<Mutex<String>>,
}

fn origin(status_line: &'static str, body: &'static str) -> Origin {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let accepted = Arc::new(AtomicUsize::new(0));
    let received = Arc::new(Mutex::new(String::new()));
    let (a, r) = (accepted.clone(), received.clone());
    std::thread::spawn(move || {
        for conn in listener.incoming() {
            let Ok(mut conn) = conn else { break };
            a.fetch_add(1, Ordering::SeqCst);
            let mut buf = vec![0u8; 8192];
            let mut got = Vec::new();
            conn.set_read_timeout(Some(Duration::from_millis(300)))
                .unwrap();
            while let Ok(n) = conn.read(&mut buf) {
                if n == 0 {
                    break;
                }
                got.extend_from_slice(&buf[..n]);
                if got.windows(4).any(|w| w == b"\r\n\r\n") {
                    break;
                }
            }
            // A body after the head, if any, arrives in a later read.
            while let Ok(n) = conn.read(&mut buf) {
                if n == 0 {
                    break;
                }
                got.extend_from_slice(&buf[..n]);
            }
            *r.lock().unwrap() = String::from_utf8_lossy(&got).to_string();
            let _ = write!(
                conn,
                "{status_line}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
        }
    });
    Origin {
        port,
        accepted,
        received,
    }
}

fn config() -> Config {
    Config {
        bind: Ipv4Addr::LOCALHOST.into(),
        allow: vec!["127.0.0.1".into()],
        ports: vec![],
        allow_private: true,
        max_connections: 64,
        idle: Duration::from_secs(5),
        trace: None,
    }
}

fn with_port(mut c: Config, port: u16) -> Config {
    c.ports.push(port);
    c
}

fn exchange(proxy: &Proxy, request: &str) -> String {
    let mut s = TcpStream::connect(proxy.addr()).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    s.write_all(request.as_bytes()).unwrap();
    let mut out = String::new();
    let _ = s.read_to_string(&mut out);
    out
}

fn wait_for(proxy: &Proxy, n: usize) -> Vec<Entry> {
    for _ in 0..100 {
        let t = proxy.trace();
        if t.len() >= n {
            return t;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    panic!("the trace never reached {n} entries: {:?}", proxy.trace());
}

#[test]
fn an_allowed_http_request_is_forwarded_and_traced_without_its_query() {
    let o = origin("HTTP/1.1 200 OK", "hello");
    let dir = tempfile::tempdir().unwrap();
    let trace = dir.path().join("trace.jsonl");
    let mut c = with_port(config(), o.port);
    c.trace = Some(trace.clone());
    let proxy = Proxy::start(c).unwrap();
    let reply = exchange(
        &proxy,
        &format!(
            "GET http://127.0.0.1:{}/a/b?token=SECRETVALUE HTTP/1.1\r\nHost: ignored\r\nAuthorization: Bearer BEARERVALUE\r\nProxy-Authorization: Basic PROXYCRED\r\nX-Keep: yes\r\n\r\n",
            o.port
        ),
    );
    assert!(reply.starts_with("HTTP/1.1 200 OK"), "{reply}");
    assert!(reply.ends_with("hello"));

    let t = wait_for(&proxy, 1);
    assert_eq!(t[0].kind, "http");
    assert_eq!(t[0].method.as_deref(), Some("GET"));
    assert_eq!(t[0].path.as_deref(), Some("/a/b"));
    assert_eq!((t[0].status, t[0].allowed), (Some(200), true));
    assert_eq!(t[0].bytes_down, reply.len() as u64);

    // The origin saw the origin-form path with its query, its own Host, the headers it should
    // and none of the proxy's.
    let seen = o.received.lock().unwrap().clone();
    assert!(
        seen.starts_with("GET /a/b?token=SECRETVALUE HTTP/1.1\r\n"),
        "{seen}"
    );
    assert!(seen.contains(&format!("Host: 127.0.0.1:{}\r\n", o.port)));
    assert!(seen.contains("X-Keep: yes") && seen.contains("Authorization: Bearer BEARERVALUE"));
    assert!(!seen.contains("PROXYCRED") && !seen.to_lowercase().contains("proxy-"));
    assert!(seen.contains("Connection: close"));

    // Neither the query nor a header value is in the trace.
    let text = std::fs::read_to_string(trace).unwrap();
    assert_eq!(text.lines().count(), 1);
    for secret in ["SECRETVALUE", "BEARERVALUE", "PROXYCRED"] {
        assert!(!text.contains(secret), "{secret} leaked into the trace");
    }
    let line: serde_json::Value = serde_json::from_str(text.lines().next().unwrap()).unwrap();
    assert_eq!(line["host"], "127.0.0.1");
    assert!(line["ts"].as_f64().unwrap() > 1.0e9);
}

#[test]
fn a_request_body_is_forwarded_by_its_content_length() {
    let o = origin("HTTP/1.1 201 Created", "ok");
    let proxy = Proxy::start(with_port(config(), o.port)).unwrap();
    let reply = exchange(
        &proxy,
        &format!(
            "POST http://127.0.0.1:{}/up HTTP/1.1\r\nContent-Length: 11\r\n\r\nhello world",
            o.port
        ),
    );
    assert!(reply.starts_with("HTTP/1.1 201 Created"), "{reply}");
    assert!(o.received.lock().unwrap().ends_with("\r\n\r\nhello world"));
    let t = wait_for(&proxy, 1);
    assert_eq!((t[0].bytes_up, t[0].status), (11, Some(201)));
}

#[test]
fn a_host_that_is_not_allowed_is_refused_and_never_contacted() {
    let o = origin("HTTP/1.1 200 OK", "x");
    let mut c = with_port(config(), o.port);
    c.allow = vec!["only.example.com".into()];
    let proxy = Proxy::start(c).unwrap();
    let reply = exchange(
        &proxy,
        &format!("GET http://127.0.0.1:{}/ HTTP/1.1\r\n\r\n", o.port),
    );
    assert!(reply.starts_with("HTTP/1.1 403"), "{reply}");
    let t = wait_for(&proxy, 1);
    assert!(!t[0].allowed);
    assert_eq!(t[0].reason.as_deref(), Some("host not allowed"));
    assert_eq!(o.accepted.load(Ordering::SeqCst), 0);
}

#[test]
fn a_port_that_is_not_listed_is_refused() {
    let o = origin("HTTP/1.1 200 OK", "x");
    let proxy = Proxy::start(config()).unwrap(); // no ports at all
    let reply = exchange(
        &proxy,
        &format!("GET http://127.0.0.1:{}/ HTTP/1.1\r\n\r\n", o.port),
    );
    assert!(reply.starts_with("HTTP/1.1 403"));
    assert_eq!(
        wait_for(&proxy, 1)[0].reason.as_deref(),
        Some("port not allowed")
    );
    assert_eq!(o.accepted.load(Ordering::SeqCst), 0);
}

#[test]
fn a_private_address_is_refused_even_when_its_name_is_allowed() {
    let o = origin("HTTP/1.1 200 OK", "x");
    let mut c = with_port(config(), o.port);
    c.allow_private = false;
    let proxy = Proxy::start(c).unwrap();
    let reply = exchange(
        &proxy,
        &format!("GET http://127.0.0.1:{}/ HTTP/1.1\r\n\r\n", o.port),
    );
    assert!(reply.starts_with("HTTP/1.1 403"), "{reply}");
    assert_eq!(
        wait_for(&proxy, 1)[0].reason.as_deref(),
        Some("address is not public")
    );
    assert_eq!(o.accepted.load(Ordering::SeqCst), 0);
}

#[test]
fn a_connect_tunnel_carries_bytes_both_ways_and_counts_them() {
    let echo = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = echo.local_addr().unwrap().port();
    std::thread::spawn(move || {
        if let Ok((mut c, _)) = echo.accept() {
            let mut buf = [0u8; 64];
            while let Ok(n) = c.read(&mut buf) {
                if n == 0 || c.write_all(&buf[..n]).is_err() {
                    break;
                }
            }
        }
    });
    let proxy = Proxy::start(with_port(config(), port)).unwrap();
    let mut s = TcpStream::connect(proxy.addr()).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    // The first tunnel bytes ride in the same write as the CONNECT head.
    s.write_all(format!("CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\nping").as_bytes())
        .unwrap();
    let mut got = vec![0u8; 64];
    let mut text = String::new();
    while !text.ends_with("ping") {
        let n = s.read(&mut got).unwrap();
        assert!(n > 0, "closed early: {text:?}");
        text.push_str(&String::from_utf8_lossy(&got[..n]));
    }
    assert!(text.starts_with("HTTP/1.1 200 Connection Established\r\n\r\n"));
    s.write_all(b"second").unwrap();
    let mut echoed = String::new();
    while !echoed.ends_with("second") {
        let n = s.read(&mut got).unwrap();
        assert!(n > 0);
        echoed.push_str(&String::from_utf8_lossy(&got[..n]));
    }
    drop(s);
    let t = wait_for(&proxy, 1);
    assert_eq!(t[0].kind, "connect");
    assert_eq!((t[0].bytes_up, t[0].bytes_down), (10, 10));
    assert_eq!((t[0].method.clone(), t[0].allowed), (None, true));
}

#[test]
fn a_connect_to_a_refused_target_is_403_and_traced() {
    let proxy = Proxy::start(config()).unwrap();
    let reply = exchange(&proxy, "CONNECT evil.example.com:443 HTTP/1.1\r\n\r\n");
    assert!(reply.starts_with("HTTP/1.1 403"), "{reply}");
    let t = wait_for(&proxy, 1);
    assert_eq!(
        (t[0].kind, t[0].host.as_str(), t[0].port),
        ("connect", "evil.example.com", 443)
    );
    assert_eq!(t[0].reason.as_deref(), Some("host not allowed"));
}

#[test]
fn malformed_oversized_and_unsupported_requests_are_refused_without_a_trace_entry_for_a_target() {
    let proxy = Proxy::start(config()).unwrap();
    assert!(exchange(&proxy, "GET / HTTP/1.1\r\n\r\n").starts_with("HTTP/1.1 400"));
    assert!(exchange(&proxy, "nonsense\r\n\r\n").starts_with("HTTP/1.1 400"));
    assert!(exchange(&proxy, "GET http://127.0.0.1/ HTTP/2.0\r\n\r\n").starts_with("HTTP/1.1 400"));
    let long = format!(
        "GET http://127.0.0.1/ HTTP/1.1\r\nX: {}\r\n\r\n",
        "a".repeat(20_000)
    );
    assert!(exchange(&proxy, &long).starts_with("HTTP/1.1 431"));
    let chunked = "POST http://127.0.0.1:1/ HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n";
    assert!(exchange(&proxy, chunked).starts_with("HTTP/1.1 501"));
    assert!(exchange(&proxy, "CONNECT nocolonport HTTP/1.1\r\n\r\n").starts_with("HTTP/1.1 403"));
    assert!(exchange(&proxy, "CONNECT :443 HTTP/1.1\r\n\r\n").starts_with("HTTP/1.1 400"));
}

#[test]
fn an_unresolvable_host_is_a_refusal_not_a_hang() {
    let mut c = config();
    c.allow = vec!["no-such-host.invalid".into()];
    c.ports = vec![80];
    let proxy = Proxy::start(c).unwrap();
    let reply = exchange(&proxy, "GET http://no-such-host.invalid/ HTTP/1.1\r\n\r\n");
    assert!(reply.starts_with("HTTP/1.1 403"), "{reply}");
    assert_eq!(
        wait_for(&proxy, 1)[0].reason.as_deref(),
        Some("host did not resolve")
    );
}

#[test]
fn host_patterns_match_a_name_or_its_subdomains_and_nothing_else() {
    let allow = |p: &[&str]| p.iter().map(|s| s.to_string()).collect::<Vec<_>>();
    let a = allow(&["api.example.com", "*.pypi.org"]);
    assert!(host_allowed(&a, "api.example.com"));
    assert!(host_allowed(&a, "API.Example.COM."));
    assert!(host_allowed(&a, "files.pypi.org"));
    assert!(host_allowed(&a, "a.b.pypi.org"));
    assert!(
        !host_allowed(&a, "pypi.org"),
        "the bare domain is not a subdomain"
    );
    assert!(!host_allowed(&a, "evilpypi.org"));
    assert!(!host_allowed(&a, "pypi.org.evil.com"));
    assert!(!host_allowed(&a, "example.com"));
    assert!(!host_allowed(&a, "xapi.example.com"));
}

#[test]
fn the_proxy_listens_on_loopback_unless_told_otherwise_and_stops_when_bound_to_every_address() {
    let loopback = Proxy::start(config()).unwrap();
    assert!(loopback.addr().ip().is_loopback());
    let unspecified: IpAddr = Ipv4Addr::UNSPECIFIED.into();
    let o = origin("HTTP/1.1 200 OK", "ok");
    let mut wide = Proxy::start(Config {
        bind: unspecified,
        ..with_port(config(), o.port)
    })
    .unwrap();
    assert!(wide.addr().ip().is_unspecified());
    // It serves on loopback too, and stop() returns (it wakes accept through loopback, not 0.0.0.0).
    let port = wide.addr().port();
    let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    write!(s, "GET http://127.0.0.1:{}/x HTTP/1.1\r\n\r\n", o.port).unwrap();
    let mut reply = String::new();
    let _ = s.read_to_string(&mut reply);
    assert!(
        reply.starts_with("HTTP/1.1 200 OK") && reply.ends_with("ok"),
        "{reply}"
    );
    wide.stop();
}

#[test]
fn a_list_that_allows_everything_or_nothing_is_refused_at_start() {
    let start = |allow: Vec<&str>| {
        Proxy::start(Config {
            allow: allow.into_iter().map(String::from).collect(),
            ..Config::default()
        })
        .err()
    };
    assert!(matches!(start(vec![]), Some(EgressError::NothingAllowed)));
    for bad in ["*", "*.", "a*b.com", "http://x.com", "host:80", ""] {
        assert!(
            matches!(start(vec![bad]), Some(EgressError::BadPattern(_))),
            "{bad:?}"
        );
    }
    assert!(start(vec!["example.com", "*.example.org", "10.1.2.3", "::1"]).is_none());
}

#[test]
fn a_stopped_proxy_accepts_no_more_connections() {
    let mut proxy = Proxy::start(config()).unwrap();
    let addr = proxy.addr();
    proxy.stop();
    // The listener is gone once the accept thread has been joined. A connect can still succeed
    // against the OS backlog on some platforms, but nothing answers it.
    if let Ok(mut s) = TcpStream::connect_timeout(&addr, Duration::from_millis(300)) {
        s.set_read_timeout(Some(Duration::from_millis(300)))
            .unwrap();
        let _ = s.write_all(b"GET http://127.0.0.1/ HTTP/1.1\r\n\r\n");
        let mut out = String::new();
        let _ = s.read_to_string(&mut out);
        assert!(out.is_empty(), "a stopped proxy answered: {out}");
    }
}

#[test]
fn the_private_ranges_are_all_refused() {
    // Through the public API: each literal address is allowed by name and must still be
    // refused as not public.
    for ip in [
        "10.0.0.1",
        "172.16.5.5",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "0.1.2.3",
        "224.0.0.1",
        "255.255.255.255",
        "198.18.0.1",
        "192.0.0.1",
        "240.0.0.1",
        "::1",
        "fc00::1",
        "fe80::1",
        "::ffff:10.0.0.1",
    ] {
        let mut c = config();
        c.allow = vec![ip.to_string()];
        c.allow_private = false;
        c.ports = vec![80];
        c.idle = Duration::from_millis(500);
        let proxy = Proxy::start(c).unwrap();
        let target = if ip.contains(':') {
            format!("[{ip}]")
        } else {
            ip.to_string()
        };
        let reply = exchange(&proxy, &format!("GET http://{target}/ HTTP/1.1\r\n\r\n"));
        assert!(reply.starts_with("HTTP/1.1 403"), "{ip}: {reply}");
        let t = wait_for(&proxy, 1);
        assert_eq!(
            t[0].reason.as_deref(),
            Some("address is not public"),
            "{ip}"
        );
    }
}

#[test]
fn a_header_named_by_connection_and_the_scheme_in_capitals_are_handled() {
    let o = origin("HTTP/1.1 200 OK", "x");
    let proxy = Proxy::start(with_port(config(), o.port)).unwrap();
    let reply = exchange(
        &proxy,
        &format!(
            "GET HTTP://127.0.0.1:{}/ HTTP/1.1\r\nConnection: X-Hop, keep-alive\r\nX-Hop: private\r\nX-Stay: public\r\n\r\n",
            o.port
        ),
    );
    assert!(reply.starts_with("HTTP/1.1 200 OK"), "{reply}");
    let seen = o.received.lock().unwrap().clone();
    assert!(seen.contains("X-Stay: public"));
    assert!(!seen.contains("X-Hop"), "{seen}");
}

#[test]
fn a_head_ended_by_bare_line_feeds_is_not_accepted_as_complete() {
    let mut c = config();
    c.idle = Duration::from_millis(400);
    let proxy = Proxy::start(c).unwrap();
    let reply = exchange(&proxy, "GET http://127.0.0.1:1/ HTTP/1.1\nX: y\n\n");
    assert!(reply.starts_with("HTTP/1.1 400"), "{reply}");
    assert!(proxy.trace().is_empty());
}

#[test]
fn the_connection_limit_refuses_the_one_over_it() {
    let mut c = config();
    c.max_connections = 1;
    let proxy = Proxy::start(c).unwrap();
    // The first connection is held open without sending a head.
    let held = TcpStream::connect(proxy.addr()).unwrap();
    // The proxy counts the held connection only once its accept loop has seen it, which on a
    // loaded runner is later than a fixed sleep. A probe that arrives first is served and gives
    // its slot back at once, so asking again until the refusal appears is sound; it must appear.
    let mut reply = String::new();
    for _ in 0..40 {
        std::thread::sleep(Duration::from_millis(250));
        reply = exchange(&proxy, "GET http://127.0.0.1:1/ HTTP/1.1\r\n\r\n");
        if reply.starts_with("HTTP/1.1 503") {
            break;
        }
    }
    assert!(reply.starts_with("HTTP/1.1 503"), "{reply}");
    drop(held);
}
