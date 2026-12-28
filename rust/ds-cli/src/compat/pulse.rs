//! `ds pulse` with no `--refresh`: the cached health report, `interfaces/cli/commands/pulse.py`.
//!
//! The command reads `<home>/meta/pulse-latest.json` (`core.config.state.read_pulse`) and prints
//! a few lines of it. `--refresh` collects the report (git, `gh`, the authority) and is not
//! here; the router never forwards a flag, so it stays Python's.
//!
//! Declined (`None`, so Python answers) where the Python behaviour is a traceback, a refusal
//! only its guards can word, or something this port does not reproduce exactly:
//!
//! * no home to resolve, or an authority without `_schema_version` (the lost-authority refusal
//!   and `assert_may_create_database` are Python's);
//! * a pulse file that is not UTF-8, is not an object, or carries a `schema_version` newer than
//!   1 or not an integer (`SchemaVersionError`, a traceback);
//! * an `attempted_at` or `timestamp` that is not in the one spelling of `datetime.fromisoformat`
//!   this reads (`YYYY-MM-DDTHH:MM:SS[.ffffff][Z|+HH:MM]`): those two decide `pulse_unfinished`;
//! * any printed text that is not ASCII (Python encodes stdout with the locale's codec, which on
//!   Windows is not UTF-8 when piped).

use ds_authority::pyjson::{loads, PyJson};

use super::pyout::{locate, text};
use super::{has_authority_schema, Env, Outcome};

const FILE: &str = "pulse-latest.json";

pub fn run(home: Option<&str>, env: &Env) -> Option<Outcome> {
    let at = locate(home, env)?;
    if !has_authority_schema(&at.db) {
        return None;
    }
    let meta = at.home.join("meta");
    let outcome = match read(&meta.join(FILE))? {
        Some(stats) => render(&stats)?,
        None => Outcome {
            stdout: text("No pulse recorded yet. Run `ds pulse --refresh`."),
            stderr: String::new(),
            code: 0,
        },
    };
    // `paths.meta_dir()` creates the home's `meta` directory whether or not a pulse is there;
    // done last, so a declined command leaves nothing behind.
    std::fs::create_dir_all(&meta).ok()?;
    Some(outcome)
}

/// `state.read_pulse()`: `Some(None)` is an empty answer (`{}`), `None` is a case to decline.
fn read(path: &std::path::Path) -> Option<Option<PyJson>> {
    if !path.is_file() {
        return Some(None);
    }
    let bytes = match std::fs::read(path) {
        Ok(b) => b,
        // `except OSError: return {}`
        Err(_) => return Some(None),
    };
    let body = String::from_utf8(bytes).ok()?;
    let doc = match loads(&body) {
        Ok(doc) => doc,
        Err(ds_authority::pyjson::LoadError::Decode(_)) => return Some(None),
        Err(_) => return None,
    };
    let PyJson::Dict(items) = &doc else {
        return None;
    };
    // `_check_schema`: `stored = doc.get("schema_version", 1)`.
    match doc.get("schema_version") {
        None | Some(PyJson::Bool(_)) => {}
        Some(PyJson::Int(digits)) => {
            if digits.parse::<i64>().map_or(true, |n| n > 1) {
                return None;
            }
        }
        Some(_) => return None,
    }
    // `if not stats`
    Some(if items.is_empty() { None } else { Some(doc) })
}

fn ascii(shown: &str) -> Option<&str> {
    shown.is_ascii().then_some(shown)
}

fn render(stats: &PyJson) -> Option<Outcome> {
    let attempted = stats.get("attempted_at");
    let unfinished = unfinished(stats)?;
    let timestamp_truthy = stats.get("timestamp").is_some_and(PyJson::truthy);
    let mut out = String::new();
    if unfinished && !timestamp_truthy {
        let started = ascii(&attempted?.py_str())?.to_string();
        return Some(Outcome {
            stdout: text(&format!(
                "No completed pulse yet: the last run (started {started}) did not finish. \
                 Run `ds pulse --refresh`."
            )),
            stderr: String::new(),
            code: 0,
        });
    }
    let health = stats
        .get("health")
        .map_or_else(|| "UNKNOWN".to_string(), PyJson::py_str);
    out.push_str(&format!("\n[dream-studio] Pulse - {}\n", ascii(&health)?));
    for (label, key) in [
        ("Stale branches", "stale_branches"),
        ("Overdue milestones", "overdue_milestones"),
        ("Open PRs", "open_prs"),
        ("Pending draft lessons", "pending_drafts"),
        ("Stale domain agents", "stale_agents"),
        ("Degraded skills", "degraded_skills"),
        ("Open escalations", "escalations"),
    ] {
        if let Some(value) = stats.get(key).filter(|v| v.truthy()) {
            out.push_str(&format!("  {label:<24} {}\n", ascii(&value.py_str())?));
        }
    }
    if let Some(ts) = stats.get("timestamp").filter(|v| v.truthy()) {
        out.push_str(&format!("  {:<24} {}\n", "Collected", ascii(&ts.py_str())?));
    }
    if unfinished {
        out.push_str(&format!(
            "  {:<24} started {} and did not finish\n",
            "Last run",
            ascii(&attempted?.py_str())?
        ));
    }
    out.push_str("\n  Full report: raw_operational_snapshots.report_body in the authority.");
    Some(Outcome {
        stdout: text(&out),
        stderr: String::new(),
        code: 0,
    })
}

/// `pulse_collector.pulse_unfinished(stats)`: an attempt newer than the collection, or an
/// attempt with no collection at all. `None` when a time is in a spelling this does not read.
fn unfinished(stats: &PyJson) -> Option<bool> {
    let Some(attempted) = parse(stats.get("attempted_at"))? else {
        return Some(false);
    };
    Some(match parse(stats.get("timestamp"))? {
        None => true,
        Some(collected) => attempted > collected,
    })
}

/// `_parse`: `Some(None)` is Python's `None` (absent, not a string, empty), `Some(Some(t))` is
/// microseconds since the epoch of the aware time (a naive one is read as UTC), and `None` is
/// a string outside the supported spelling.
fn parse(value: Option<&PyJson>) -> Option<Option<i128>> {
    let ts = match value {
        Some(PyJson::Str(s)) if !s.is_empty() => s,
        _ => return Some(None),
    };
    Some(Some(iso_micros(ts)?))
}

fn digits(s: &str, from: usize, len: usize) -> Option<i64> {
    let part = s.get(from..from + len)?;
    if !part.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    part.parse().ok()
}

/// `YYYY-MM-DDTHH:MM:SS[.f{1,6}][Z|+HH:MM|-HH:MM]` as microseconds since 1970-01-01T00:00:00Z.
fn iso_micros(s: &str) -> Option<i128> {
    if !s.is_ascii() || s.len() < 19 {
        return None;
    }
    let b = s.as_bytes();
    if b[4] != b'-' || b[7] != b'-' || b[10] != b'T' || b[13] != b':' || b[16] != b':' {
        return None;
    }
    let (year, month, day) = (digits(s, 0, 4)?, digits(s, 5, 2)?, digits(s, 8, 2)?);
    let (hour, minute, second) = (digits(s, 11, 2)?, digits(s, 14, 2)?, digits(s, 17, 2)?);
    let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    let month_days = [
        31,
        if leap { 29 } else { 28 },
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
        31,
    ];
    if year < 1
        || !(1..=12).contains(&month)
        || day < 1
        || day > month_days[(month - 1) as usize]
        || hour > 23
        || minute > 59
        || second > 59
    {
        return None;
    }
    let mut rest = &s[19..];
    let mut micros: i64 = 0;
    if let Some(frac) = rest.strip_prefix('.') {
        let n = frac.bytes().take_while(u8::is_ascii_digit).count();
        if !(1..=6).contains(&n) {
            return None;
        }
        micros = digits(frac, 0, n)? * 10_i64.pow(6 - n as u32);
        rest = &frac[n..];
    }
    let offset_minutes: i64 = if rest.is_empty() || rest == "Z" {
        0
    } else {
        let sign = match rest.as_bytes()[0] {
            b'+' => 1,
            b'-' => -1,
            _ => return None,
        };
        if rest.len() != 6 || rest.as_bytes()[3] != b':' {
            return None;
        }
        let (oh, om) = (digits(rest, 1, 2)?, digits(rest, 4, 2)?);
        if oh > 23 || om > 59 {
            return None;
        }
        sign * (oh * 60 + om)
    };
    // Days from civil (Howard Hinnant's algorithm).
    let (y, m) = if month <= 2 {
        (year - 1, month + 9)
    } else {
        (year, month - 3)
    };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * m + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    let seconds = days * 86_400 + hour * 3_600 + minute * 60 + second - offset_minutes * 60;
    Some(i128::from(seconds) * 1_000_000 + i128::from(micros))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn iso_micros_is_the_epoch_offset_of_the_instant() {
        assert_eq!(iso_micros("1970-01-01T00:00:00"), Some(0));
        assert_eq!(iso_micros("1970-01-01T00:00:00Z"), Some(0));
        assert_eq!(iso_micros("1970-01-01T01:00:00+01:00"), Some(0));
        assert_eq!(iso_micros("1969-12-31T23:00:00-01:00"), Some(0));
        assert_eq!(iso_micros("1970-01-01T00:00:01.5"), Some(1_500_000));
        assert_eq!(iso_micros("2000-03-01T00:00:00"), Some(951_868_800_000_000));
        assert_eq!(
            iso_micros("2024-02-29T12:00:00"),
            Some(1_709_208_000_000_000)
        );
    }

    /// The spellings `iso_micros` reads, against `datetime.fromisoformat` aware-or-UTC, over a
    /// corpus that runs every field's boundaries: whatever the port answers, Python answered.
    #[test]
    fn iso_micros_agrees_with_fromisoformat_on_a_corpus() {
        let mut corpus: Vec<String> = Vec::new();
        for year in [1, 1969, 1970, 1999, 2000, 2024, 2100, 9999] {
            for (m, d) in [
                (1, 1),
                (2, 28),
                (2, 29),
                (2, 30),
                (4, 30),
                (4, 31),
                (12, 31),
                (13, 1),
                (0, 1),
            ] {
                corpus.push(format!("{year:04}-{m:02}-{d:02}T12:34:56"));
            }
        }
        for t in [
            "00:00:00", "23:59:59", "24:00:00", "12:60:00", "12:00:60", "99:99:99",
        ] {
            corpus.push(format!("2024-06-15T{t}"));
        }
        for frac in ["", ".1", ".12", ".123456", ".0000001", ".", ".x"] {
            for zone in [
                "", "Z", "+00:00", "-00:00", "+05:30", "-23:59", "+24:00", "+01:60", "+0100", "z",
            ] {
                corpus.push(format!("2024-06-15T10:20:30{frac}{zone}"));
            }
        }
        for odd in [
            "2024-06-15 10:20:30",
            "2024-06-15t10:20:30",
            "2024-06-15T10:20",
            "2024-06-15",
            "20240615T102030",
            "2024-6-15T10:20:30",
            " 2024-06-15T10:20:30",
            "2024-06-15T10:20:30 ",
            "0000-01-01T00:00:00",
            "-001-01-01T00:00:00",
            "2024-06-15T10:20:30+01:00:30",
        ] {
            corpus.push(odd.to_string());
        }
        let want = ds_golden::golden(
            env!("CARGO_MANIFEST_DIR"),
            "pulse_iso_times",
            &serde_json::json!(corpus),
            |py| {
                let file = tempfile::NamedTempFile::new().unwrap();
                std::fs::write(file.path(), serde_json::json!(corpus).to_string()).unwrap();
                let tool = ds_golden::repo_root().join("rust/ds-cli/tools/iso_micros_reference.py");
                let answer = py.script(tool.to_str().unwrap(), &[file.path().to_str().unwrap()]);
                serde_json::from_str(&answer).unwrap()
            },
        );
        let want = want.as_array().unwrap();
        let mut read = 0;
        for (s, w) in corpus.iter().zip(want) {
            if let Some(got) = iso_micros(s) {
                read += 1;
                assert_eq!(serde_json::json!(got as i64), *w, "{s}");
            }
        }
        assert!(
            read > 40,
            "the corpus must exercise the reader ({read} read)"
        );
    }

    #[test]
    fn spellings_outside_the_supported_one_are_declined() {
        for bad in [
            "2024-02-30T00:00:00",
            "2023-02-29T00:00:00",
            "2024-13-01T00:00:00",
            "2024-01-01 00:00:00",
            "2024-01-01T24:00:00",
            "2024-01-01T00:00",
            "2024-01-01T00:00:00.1234567",
            "2024-01-01T00:00:00+0100",
            "2024-01-01",
            "20240101T000000",
            "2024-01-01T00:00:00+01:00:30",
        ] {
            assert_eq!(iso_micros(bad), None, "{bad}");
        }
    }
}
