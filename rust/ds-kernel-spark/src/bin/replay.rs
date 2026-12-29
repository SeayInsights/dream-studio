//! Replays the vectors of kernel/spark through the SPARK core (feature `ada`) and reports
//! passed/total per kind and the time taken. The events are replayed from `events.jsonl` (JSON
//! text, through `convert::event_from_json`); the UUID, timestamp and route vectors come from
//! `vectors.tsv`. Without the feature it only parses the files, so the binary-size comparison has
//! the same Rust code on both sides.
//!
//! usage: replay [path/to/vectors.tsv [path/to/events.jsonl]]   exit status 0 only if every vector passed
use ds_kernel_spark::vectors;
use std::time::Instant;

fn main() {
    let path = std::env::args()
        .nth(1)
        .unwrap_or_else(|| "vectors.tsv".into());
    let text = std::fs::read_to_string(&path).expect("read vectors");
    let jpath = std::env::args().nth(2).unwrap_or_else(|| {
        std::path::Path::new(&path)
            .with_file_name("events.jsonl")
            .to_string_lossy()
            .into_owned()
    });
    let jtext = std::fs::read_to_string(&jpath).expect("read events.jsonl");
    let t0 = Instant::now();
    let v = vectors::parse(&text);
    let json_events = vectors::parse_events_jsonl(&jtext);
    let parse_ms = t0.elapsed().as_secs_f64() * 1000.0;
    println!(
        "parsed {} json events, {} uuids, {} iso + {} iso product, {} route queries in {:.2} ms",
        json_events.len(),
        v.uuids.len(),
        v.isos.len(),
        v.iso_product.len(),
        v.route_queries.len(),
        parse_ms
    );
    run(&v, &json_events);
}

#[cfg(not(feature = "ada"))]
fn run(_v: &vectors::Vectors, _events: &[vectors::JsonEvent]) {
    println!("built without the `ada` feature: no SPARK core linked, nothing replayed");
}

#[cfg(feature = "ada")]
fn run(v: &vectors::Vectors, events: &[vectors::JsonEvent]) {
    use ds_kernel_spark::spark;
    let tax = spark::Taxonomy::new(&v.taxonomy);
    let routes = spark::Routes::new(&v.routes);
    let (mut ok, mut tot) = ([0usize; 4], [0usize; 4]);
    let names = ["EVENT", "UUID", "ISO", "ROUTE"];
    let mut shown = 0;
    let mut fail = |kind: &str, what: String| {
        if shown < 40 {
            shown += 1;
            println!("FAIL {kind}: {what}");
        }
    };

    let t = Instant::now();
    for e in events {
        tot[0] += 1;
        match spark::validate_json(&e.event, &tax) {
            Ok(got) if got.describe() == e.expected => ok[0] += 1,
            other => fail(
                "EVENT",
                format!("{} want {} got {:?}", e.id, e.expected, other),
            ),
        }
    }
    let t_events = t.elapsed();
    let t = Instant::now();
    for (s, want) in &v.uuids {
        tot[1] += 1;
        match spark::uuid_ok(s) {
            Ok(got) if got == *want => ok[1] += 1,
            other => fail(
                "UUID",
                format!(
                    "{:?} want {want} got {:?}",
                    String::from_utf8_lossy(s),
                    other
                ),
            ),
        }
    }
    let t_uuid = t.elapsed();
    let t = Instant::now();
    for (s, want) in v.isos.iter().chain(v.iso_product.iter()) {
        tot[2] += 1;
        match spark::timestamp_ok(s) {
            Ok(got) if got == *want => ok[2] += 1,
            // The Ada driver counts a string over 128 bytes as a failure; same here (BadInput).
            other => fail(
                "ISO",
                format!(
                    "{:?} want {want} got {:?}",
                    String::from_utf8_lossy(s),
                    other
                ),
            ),
        }
    }
    let t_iso = t.elapsed();
    let t = Instant::now();
    for (n, reg, b, a) in &v.route_queries {
        tot[3] += 1;
        let want = (*reg, *b, *a);
        match spark::route_lookup(&routes, n) {
            Ok(d) if (d.registered, d.business, d.ai) == want => ok[3] += 1,
            other => fail(
                "ROUTE",
                format!(
                    "{:?} want {want:?} got {:?}",
                    String::from_utf8_lossy(n),
                    other
                ),
            ),
        }
    }
    let t_route = t.elapsed();
    let mut all = true;
    for k in 0..4 {
        println!("{}: {} / {}", names[k], ok[k], tot[k]);
        all &= ok[k] == tot[k] && tot[k] > 0;
    }
    let total = (t_events + t_uuid + t_iso + t_route).as_secs_f64() * 1000.0;
    println!(
        "replay time ms: events {:.2}, uuid {:.2}, iso {:.2} ({} calls), route {:.2}, total {:.2}",
        t_events.as_secs_f64() * 1000.0,
        t_uuid.as_secs_f64() * 1000.0,
        t_iso.as_secs_f64() * 1000.0,
        tot[2],
        t_route.as_secs_f64() * 1000.0,
        total
    );
    spark::finalize();
    if all {
        println!("ALL VECTORS PASSED");
    } else {
        println!("VECTORS FAILED");
        std::process::exit(1);
    }
}
