//! The SPARK validation core called from Rust through a C ABI.
//!
//! `model`, `convert` and `vectors` are plain Rust and always built. `convert` is the edge: it
//! turns a parsed `serde_json::Value` event into the core's flat records, and it is what a
//! caller uses. `vectors` reads the recorded test vectors. `spark` is the safe wrapper over the
//! C ABI and exists only with the `ada` feature.

pub mod model {
    /// One JSON value, reduced to the facts the core's rules need.
    #[derive(Clone, Debug)]
    pub enum Value {
        Null,
        Bool(bool),
        Number(f64),
        Str(Vec<u8>),
        Array { nonempty: bool },
        Object { nonempty: bool },
    }

    #[derive(Clone, Debug)]
    pub struct Entry {
        pub key: Vec<u8>,
        pub value: Value,
    }

    /// An event as the edge hands it over: the top object, and the contents of its `trace`
    /// and `actor` values.
    #[derive(Clone, Debug, Default)]
    pub struct EventIn {
        pub top: Vec<Entry>,
        pub trace: Vec<Entry>,
        pub actor: Vec<Entry>,
        pub overflow: bool,
    }

    /// Rule numbers in the order the rules are checked (header: DSK_EVENT_TYPE_MISSING ...).
    pub const RULE_NAMES: [&str; 9] = [
        "EVENT_TYPE_MISSING",
        "EVENT_TYPE_UNKNOWN",
        "SCHEMA_INVALID",
        "EVENT_TYPE_FORMAT",
        "TRACE_NOT_OBJECT",
        "TRACE_EMPTY",
        "EVENT_ID_INVALID",
        "TIMESTAMP_INVALID",
        "SEVERITY_INVALID",
    ];

    #[derive(Clone, Debug, PartialEq, Eq)]
    pub enum Verdict {
        Accepted,
        Refused(Vec<u8>),
        Unvalidatable,
        TooLarge,
    }

    impl Verdict {
        /// The spelling `vectors.tsv` uses for the expected answer.
        pub fn describe(&self) -> String {
            match self {
                Verdict::Accepted => "ok".into(),
                Verdict::Unvalidatable => "unvalidatable".into(),
                Verdict::TooLarge => "too_large".into(),
                Verdict::Refused(r) => {
                    let names: Vec<&str> = r.iter().map(|&i| RULE_NAMES[i as usize]).collect();
                    format!("refuse:{}", names.join(","))
                }
            }
        }
    }

    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    pub struct Destinations {
        pub registered: bool,
        pub business: bool,
        pub ai: bool,
    }
}

pub mod convert {
    //! The edge of the decision core: a parsed JSON event to the records the core is proved over.
    //!
    //! The core never sees JSON. It sees an `EventIn`: the top-level entries of the event, the
    //! entries of its `trace` and `actor` values when those are objects, and for every value only
    //! the facts the rules ask about (its kind; for a bool its value; for an array or object
    //! whether it is empty; for a number its value; for a string its bytes). Nothing inside an
    //! array, inside `payload`, or below the first level of `trace` and `actor` is looked at,
    //! because no rule does.
    //!
    //! Bounds (a string over 128 bytes, an object over 16 keys) are not enforced here: the
    //! records keep everything, and `spark::validate` sets the core's `overflow` flag when it
    //! copies them into fixed-size buffers, so the core answers `TooLarge` and never `Accepted`.
    use crate::model::{Entry, EventIn, Value};
    use serde_json::Value as Json;

    /// The only input that is not an event at all.
    #[derive(Debug, PartialEq, Eq)]
    pub enum ConvertError {
        /// The event is not a JSON object (the validators read it with `.get`).
        NotAnObject,
    }

    fn value(v: &Json) -> Value {
        match v {
            Json::Null => Value::Null,
            Json::Bool(b) => Value::Bool(*b),
            // serde_json (without arbitrary_precision) always has an f64 for a number; the core
            // asks only "is it zero" and "is it in 0..1", for which the nearest double is exact.
            Json::Number(n) => Value::Number(n.as_f64().unwrap_or(0.0)),
            Json::String(s) => Value::Str(s.as_bytes().to_vec()),
            Json::Array(a) => Value::Array {
                nonempty: !a.is_empty(),
            },
            Json::Object(o) => Value::Object {
                nonempty: !o.is_empty(),
            },
        }
    }

    fn entries(o: &serde_json::Map<String, Json>) -> Vec<Entry> {
        o.iter()
            .map(|(k, v)| Entry {
                key: k.as_bytes().to_vec(),
                value: value(v),
            })
            .collect()
    }

    fn contents(top: &serde_json::Map<String, Json>, key: &str) -> Vec<Entry> {
        match top.get(key) {
            Some(Json::Object(o)) => entries(o),
            _ => Vec::new(),
        }
    }

    /// Convert one event. Total on every JSON object; anything else is `NotAnObject`.
    pub fn event_from_json(event: &Json) -> Result<EventIn, ConvertError> {
        let top = event.as_object().ok_or(ConvertError::NotAnObject)?;
        Ok(EventIn {
            top: entries(top),
            trace: contents(top, "trace"),
            actor: contents(top, "actor"),
            overflow: false,
        })
    }
}

pub mod vectors {
    use crate::model::{Entry, EventIn, Value};

    pub struct EventVector {
        pub id: String,
        pub expected: String,
        pub event: EventIn,
    }

    #[derive(Default)]
    pub struct Vectors {
        pub taxonomy: Vec<Vec<u8>>,
        pub routes: Vec<(Vec<u8>, bool, bool)>,
        pub events: Vec<EventVector>,
        pub uuids: Vec<(Vec<u8>, bool)>,
        pub isos: Vec<(Vec<u8>, bool)>,
        /// The ISO product: dates x seps x times x tzs (in that nesting order) with its bits.
        pub iso_product: Vec<(Vec<u8>, bool)>,
        pub route_queries: Vec<(Vec<u8>, bool, bool, bool)>,
    }

    /// \\ \t \n \r \xHH
    fn unescape(s: &str) -> Vec<u8> {
        let b = s.as_bytes();
        let mut out = Vec::with_capacity(b.len());
        let mut i = 0;
        while i < b.len() {
            if b[i] == b'\\' {
                match b[i + 1] {
                    b'\\' => out.push(b'\\'),
                    b't' => out.push(b'\t'),
                    b'n' => out.push(b'\n'),
                    b'r' => out.push(b'\r'),
                    b'x' => {
                        let h = std::str::from_utf8(&b[i + 2..i + 4]).unwrap();
                        out.push(u8::from_str_radix(h, 16).unwrap());
                        i += 2;
                    }
                    c => panic!("bad escape \\{}", c as char),
                }
                i += 2;
            } else {
                out.push(b[i]);
                i += 1;
            }
        }
        out
    }

    /// One line of `events.jsonl`: the event as JSON, with the verdict the vector file expects.
    pub struct JsonEvent {
        pub id: u64,
        pub expected: String,
        pub event: serde_json::Value,
    }

    /// `events.jsonl`: one JSON object per line, `{"id":N,"source":..,"expected":..,"event":{..}}`,
    /// in the order of the `EV` records of `vectors.tsv`.
    pub fn parse_events_jsonl(text: &str) -> Vec<JsonEvent> {
        text.lines()
            .filter(|l| !l.trim().is_empty())
            .map(|l| {
                let mut v: serde_json::Value = serde_json::from_str(l).expect("events.jsonl line");
                JsonEvent {
                    id: v["id"].as_u64().expect("id"),
                    expected: v["expected"].as_str().expect("expected").to_string(),
                    event: v["event"].take(),
                }
            })
            .collect()
    }

    pub fn parse(text: &str) -> Vectors {
        let mut v = Vectors::default();
        let mut cur: Option<(String, String, EventIn)> = None;
        let mut axes: std::collections::HashMap<String, Vec<Vec<u8>>> = Default::default();
        for line in text.lines() {
            let line = line.strip_suffix('\r').unwrap_or(line);
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            let f: Vec<&str> = line.split('\t').collect();
            let field = |n: usize| f.get(n).copied().unwrap_or("");
            match f[0] {
                "TAX" => v.taxonomy.push(unescape(field(1))),
                "ROUTE" => v
                    .routes
                    .push((unescape(field(1)), field(2) == "1", field(3) == "1")),
                "EV" => {
                    cur = Some((
                        format!("{} ({})", field(1), field(2)),
                        field(3).to_string(),
                        EventIn::default(),
                    ))
                }
                "OVERFLOW" => cur.as_mut().unwrap().2.overflow = true,
                "F" => {
                    let ev = &mut cur.as_mut().unwrap().2;
                    let key = unescape(field(2));
                    let value = match field(3) {
                        "null" => Value::Null,
                        "bool" => Value::Bool(field(4) == "true"),
                        "number" => Value::Number(field(4).parse::<f64>().unwrap()),
                        "str" => Value::Str(unescape(field(4))),
                        "array" => Value::Array {
                            nonempty: field(4) == "nonempty",
                        },
                        "object" => Value::Object {
                            nonempty: field(4) == "nonempty",
                        },
                        k => panic!("unknown value kind {k}"),
                    };
                    let list = match field(1) {
                        "top" => &mut ev.top,
                        "trace" => &mut ev.trace,
                        "actor" => &mut ev.actor,
                        s => panic!("unknown scope {s}"),
                    };
                    list.push(Entry { key, value });
                }
                "END" => {
                    let (id, expected, event) = cur.take().unwrap();
                    v.events.push(EventVector {
                        id,
                        expected,
                        event,
                    });
                }
                "UUID" => v.uuids.push((unescape(field(1)), field(2) == "1")),
                "ISO" => v.isos.push((unescape(field(1)), field(2) == "1")),
                "ISO_AXIS" => {
                    axes.insert(
                        field(1).to_string(),
                        f[2..].iter().map(|s| unescape(s)).collect(),
                    );
                }
                "ISO_BITS" => {
                    let bits = field(1).as_bytes();
                    let mut idx = 0;
                    for d in &axes["dates"] {
                        for s in &axes["seps"] {
                            for t in &axes["times"] {
                                for z in &axes["tzs"] {
                                    let mut st = d.clone();
                                    st.extend_from_slice(s);
                                    st.extend_from_slice(t);
                                    st.extend_from_slice(z);
                                    v.iso_product.push((st, bits[idx] == b'1'));
                                    idx += 1;
                                }
                            }
                        }
                    }
                    assert_eq!(idx, bits.len(), "ISO product size differs from ISO_BITS");
                }
                "ROUTEQ" => v.route_queries.push((
                    unescape(field(1)),
                    field(2) == "1",
                    field(3) == "1",
                    field(4) == "1",
                )),
                t => panic!("unknown vector tag {t}"),
            }
        }
        v
    }
}

#[cfg(feature = "ada")]
pub mod spark {
    //! Safe wrapper over `kernel/spark/capi/ds_spark_core.h`.
    //!
    //! The C records are built here (the "edge"): strings over 128 bytes and objects over 16
    //! keys set `overflow` instead of being passed, which the core answers with `TooLarge`.
    //! The runtime is initialised once. The core uses no Ada secondary stack and no global state
    //! (`kernel/spark/restrictions.adc` makes the compiler refuse it), so calls from any number
    //! of threads need no lock.

    use crate::model::{Destinations, Entry, EventIn, Value, Verdict};
    use std::sync::OnceLock;

    const MAX_TEXT: usize = 128;
    const MAX_ENTRIES: usize = 16;
    const MAX_TYPES: usize = 256;
    const MAX_ROUTES: usize = 512;

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct CText {
        len: i32,
        data: [u8; MAX_TEXT],
    }
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct CEntry {
        key: CText,
        kind: u8,
        flag: u8,
        num: f64,
        str_: CText,
    }
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct CObject {
        count: i32,
        items: [CEntry; MAX_ENTRIES],
    }
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct CEvent {
        top: CObject,
        trace: CObject,
        actor: CObject,
        overflow: u8,
    }
    #[repr(C)]
    struct CTaxonomy {
        count: i32,
        names: [CText; MAX_TYPES],
    }
    #[repr(C)]
    struct CVerdict {
        rc: i32,
        state: i32,
        count: i32,
        reasons: [i32; 9],
    }
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct CRoute {
        name: CText,
        business: u8,
        ai: u8,
    }
    #[repr(C)]
    struct CRouteTable {
        count: i32,
        items: [CRoute; MAX_ROUTES],
    }
    #[repr(C)]
    struct CDestinations {
        rc: i32,
        registered: u8,
        business: u8,
        ai: u8,
    }
    #[repr(C)]
    struct CCheck {
        rc: i32,
        bit: u8,
    }

    extern "C" {
        fn dssparkinit();
        fn dssparkfinal();
        fn dsk_validate(e: *const CEvent, t: *const CTaxonomy, v: *mut CVerdict);
        fn dsk_route_lookup(t: *const CRouteTable, name: *const CText, d: *mut CDestinations);
        fn dsk_uuid_ok(s: *const CText, r: *mut CCheck);
        fn dsk_timestamp_ok(s: *const CText, r: *mut CCheck);
        fn dsk_abi_layout(out: *mut i32);
    }

    #[derive(Debug)]
    pub enum Error {
        /// The core refused a field as out of range (rc = DSK_RC_BAD_INPUT).
        BadInput,
        /// The Ada side was built from a different header than this crate.
        AbiMismatch(String),
    }

    fn zeroed<T>() -> Box<T> {
        // All-zero bytes are a valid value of every C record above (integers and doubles).
        unsafe {
            let layout = std::alloc::Layout::new::<T>();
            let p = std::alloc::alloc_zeroed(layout) as *mut T;
            assert!(!p.is_null());
            Box::from_raw(p)
        }
    }

    static READY: OnceLock<Result<(), String>> = OnceLock::new();

    /// Initialise the Ada runtime (once) and check the layouts. Called by every entry point.
    fn ready() -> Result<(), Error> {
        let r = READY.get_or_init(|| {
            unsafe { dssparkinit() };
            let mut got = [0i32; 10];
            unsafe { dsk_abi_layout(got.as_mut_ptr()) };
            let want = [
                1,
                std::mem::size_of::<CText>() as i32,
                std::mem::size_of::<CEntry>() as i32,
                std::mem::size_of::<CObject>() as i32,
                std::mem::size_of::<CEvent>() as i32,
                std::mem::size_of::<CTaxonomy>() as i32,
                std::mem::size_of::<CVerdict>() as i32,
                std::mem::size_of::<CRouteTable>() as i32,
                std::mem::size_of::<CDestinations>() as i32,
                9,
            ];
            if got == want {
                Ok(())
            } else {
                Err(format!("Ada layout {got:?}, Rust layout {want:?}"))
            }
        });
        r.clone().map_err(Error::AbiMismatch)
    }

    /// Run the Ada finalisation. For completeness; the replay does not need it.
    pub fn finalize() {
        if READY.get().is_some() {
            unsafe { dssparkfinal() };
        }
    }

    fn text(bytes: &[u8], overflow: &mut bool) -> CText {
        let mut t = CText {
            len: 0,
            data: [0; MAX_TEXT],
        };
        if bytes.len() > MAX_TEXT {
            *overflow = true;
        } else {
            t.len = bytes.len() as i32;
            t.data[..bytes.len()].copy_from_slice(bytes);
        }
        t
    }

    fn object(entries: &[Entry], overflow: &mut bool) -> CObject {
        let mut o: Box<CObject> = zeroed();
        for e in entries {
            if o.count as usize == MAX_ENTRIES {
                *overflow = true;
                break;
            }
            let c = &mut o.items[o.count as usize];
            o.count += 1;
            c.key = text(&e.key, overflow);
            match &e.value {
                Value::Null => c.kind = 0,
                Value::Bool(b) => {
                    c.kind = 1;
                    c.flag = *b as u8;
                }
                Value::Number(x) => {
                    c.kind = 2;
                    c.num = x.clamp(-1.0e308, 1.0e308); // NaN stays NaN: the core refuses it
                }
                Value::Str(s) => {
                    c.kind = 3;
                    c.str_ = text(s, overflow);
                }
                Value::Array { nonempty } => {
                    c.kind = 4;
                    c.flag = *nonempty as u8;
                }
                Value::Object { nonempty } => {
                    c.kind = 5;
                    c.flag = *nonempty as u8;
                }
            }
        }
        *o
    }

    /// The allowed event types, built once and handed to many `validate` calls.
    pub struct Taxonomy(Box<CTaxonomy>);

    impl Taxonomy {
        pub fn new(names: &[Vec<u8>]) -> Taxonomy {
            let mut t: Box<CTaxonomy> = zeroed();
            for n in names {
                assert!((t.count as usize) < MAX_TYPES);
                let mut of = false;
                t.names[t.count as usize] = text(n, &mut of);
                assert!(!of, "taxonomy name over 128 bytes");
                t.count += 1;
            }
            Taxonomy(t)
        }
    }

    pub struct Routes(Box<CRouteTable>);

    impl Routes {
        pub fn new(routes: &[(Vec<u8>, bool, bool)]) -> Routes {
            let mut t: Box<CRouteTable> = zeroed();
            for (n, b, a) in routes {
                assert!((t.count as usize) < MAX_ROUTES);
                let mut of = false;
                t.items[t.count as usize] = CRoute {
                    name: text(n, &mut of),
                    business: *b as u8,
                    ai: *a as u8,
                };
                assert!(!of, "route name over 128 bytes");
                t.count += 1;
            }
            Routes(t)
        }
    }

    pub fn validate(ev: &EventIn, tax: &Taxonomy) -> Result<Verdict, Error> {
        ready()?;
        let mut overflow = ev.overflow;
        let mut e: Box<CEvent> = zeroed();
        e.top = object(&ev.top, &mut overflow);
        e.trace = object(&ev.trace, &mut overflow);
        e.actor = object(&ev.actor, &mut overflow);
        e.overflow = overflow as u8;
        let mut v = CVerdict {
            rc: 1,
            state: 3,
            count: 0,
            reasons: [0; 9],
        };
        unsafe { dsk_validate(&*e, &*tax.0, &mut v) };
        if v.rc != 0 {
            return Err(Error::BadInput);
        }
        Ok(match v.state {
            0 => Verdict::Accepted,
            1 => Verdict::Refused(
                v.reasons[..v.count as usize]
                    .iter()
                    .map(|&r| r as u8)
                    .collect(),
            ),
            2 => Verdict::Unvalidatable,
            _ => Verdict::TooLarge,
        })
    }

    /// Convert a parsed JSON event with `convert::event_from_json` and validate it.
    pub fn validate_json(
        event: &serde_json::Value,
        tax: &Taxonomy,
    ) -> Result<Verdict, ValidateError> {
        let ev = crate::convert::event_from_json(event).map_err(ValidateError::Convert)?;
        validate(&ev, tax).map_err(ValidateError::Core)
    }

    #[derive(Debug)]
    pub enum ValidateError {
        Convert(crate::convert::ConvertError),
        Core(Error),
    }

    pub fn route_lookup(routes: &Routes, name: &[u8]) -> Result<Destinations, Error> {
        ready()?;
        let mut of = false;
        let n = text(name, &mut of);
        if of {
            // Longer than any table name: unregistered, over-record (the header says so).
            return Ok(Destinations {
                registered: false,
                business: true,
                ai: true,
            });
        }
        let mut d = CDestinations {
            rc: 1,
            registered: 0,
            business: 1,
            ai: 1,
        };
        unsafe { dsk_route_lookup(&*routes.0, &n, &mut d) };
        if d.rc != 0 {
            return Err(Error::BadInput);
        }
        Ok(Destinations {
            registered: d.registered == 1,
            business: d.business == 1,
            ai: d.ai == 1,
        })
    }

    fn check(f: unsafe extern "C" fn(*const CText, *mut CCheck), s: &[u8]) -> Result<bool, Error> {
        ready()?;
        let mut of = false;
        let t = text(s, &mut of);
        if of {
            return Err(Error::BadInput);
        }
        let mut r = CCheck { rc: 1, bit: 0 };
        unsafe { f(&t, &mut r) };
        if r.rc != 0 {
            return Err(Error::BadInput);
        }
        Ok(r.bit == 1)
    }

    pub fn uuid_ok(s: &[u8]) -> Result<bool, Error> {
        check(dsk_uuid_ok, s)
    }
    pub fn timestamp_ok(s: &[u8]) -> Result<bool, Error> {
        check(dsk_timestamp_ok, s)
    }

    /// The ABI refuses a double that is not finite by itself. GNATprove cannot show this: it
    /// assumes `'Valid` is True for the incoming double (the proof output says so), so the
    /// refusal in `dsk_abi.adb` is covered here. The safe `validate` clamps an infinity before
    /// the call, so these tests build the C record by hand and hand the core the raw bits.
    #[cfg(test)]
    mod non_finite_doubles {
        use super::*;

        /// A good event whose `confidence_score` (a number between 0 and 1) is `x`, stored
        /// without the clamp the edge applies.
        fn raw_event(x: f64) -> Box<CEvent> {
            let s = |k: &str, v: &str| Entry {
                key: k.into(),
                value: Value::Str(v.into()),
            };
            let obj = |nonempty| Value::Object { nonempty };
            let ev = EventIn {
                top: vec![
                    s("event_id", "123e4567-e89b-12d3-a456-426614174000"),
                    s("event_type", "agent.execution.completed"),
                    s("timestamp", "2026-02-01T10:00:00Z"),
                    Entry {
                        key: b"trace".to_vec(),
                        value: obj(true),
                    },
                    s("severity", "info"),
                    Entry {
                        key: b"payload".to_vec(),
                        value: obj(true),
                    },
                    Entry {
                        key: b"confidence_score".to_vec(),
                        value: Value::Number(0.5),
                    },
                ],
                trace: vec![s("project_id", "p1")],
                actor: vec![],
                overflow: false,
            };
            let mut of = false;
            let mut e: Box<CEvent> = zeroed();
            e.top = object(&ev.top, &mut of);
            e.trace = object(&ev.trace, &mut of);
            e.actor = object(&ev.actor, &mut of);
            assert!(!of);
            e.top.items[ev.top.len() - 1].num = x;
            e
        }

        fn call(e: &CEvent) -> CVerdict {
            ready().unwrap();
            let tax = Taxonomy::new(&[b"agent.execution.completed".to_vec()]);
            let mut v = CVerdict {
                rc: 99,
                state: 99,
                count: 0,
                reasons: [0; 9],
            };
            unsafe { dsk_validate(e, &*tax.0, &mut v) };
            v
        }

        #[test]
        fn nan_and_both_infinities_are_refused_through_the_abi() {
            // The control: the same record with a finite value is accepted, so a refusal below
            // is the double's doing and not something else wrong with the record.
            let v = call(&raw_event(0.5));
            assert_eq!((v.rc, v.state), (0, 0), "a finite value is accepted");
            for x in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
                let v = call(&raw_event(x));
                assert_eq!(
                    v.rc, 1,
                    "{x} must be refused as BAD_INPUT (DSK_RC_BAD_INPUT)"
                );
                assert_ne!(v.state, 0, "{x} must never be read as Accepted");
            }
        }

        #[test]
        fn a_non_finite_double_is_refused_in_an_entry_of_any_kind() {
            // The check is on every entry's `num`, whatever its kind: a string entry whose
            // unused double holds a NaN is a malformed record, not a good one.
            let mut e = raw_event(0.5);
            e.top.items[0].num = f64::NAN;
            let v = call(&e);
            assert_eq!(v.rc, 1);
        }
    }
}

/// The two CRT names the MinGW-built Ada runtime (libgnat's adaint.o) uses that the MSVC UCRT
/// spells differently. Never called by the core (they belong to Ada.Directories-style file
/// support, which the linker cannot drop because it sits in the same object); they only
/// satisfy the linker. Windows + MSVC + feature `ada` only.
#[cfg(all(feature = "ada", windows, target_env = "msvc"))]
mod msvc_shims {
    use std::ffi::c_void;
    extern "C" {
        fn _lseeki64(fd: i32, offset: i64, whence: i32) -> i64;
        fn _fstat64(fd: i32, buf: *mut c_void) -> i32;
    }
    #[no_mangle]
    pub unsafe extern "C" fn lseek64(fd: i32, offset: i64, whence: i32) -> i64 {
        _lseeki64(fd, offset, whence)
    }
    #[no_mangle]
    pub unsafe extern "C" fn fstat64(fd: i32, buf: *mut c_void) -> i32 {
        _fstat64(fd, buf)
    }
}
