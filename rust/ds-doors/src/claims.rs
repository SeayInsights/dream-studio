//! `core/gates/unverified_claims.py`: an asserted absence or a stated measurement in a
//! description that cites nothing, reported as the one advisory line a door adds to its result.

use std::sync::OnceLock;

use ds_authority::pytext;
use regex::Regex;

fn citation() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(
            r"(?i)(\d+\s+(passed|failed|skipped|xfailed|errored)|::[A-Za-z_][A-Za-z0-9_]*|[\w./\\-]+\.(py|md|yaml|json|txt):\d+|\b[0-9a-f]{7,40}\b|Overall:\s*(PASS|FAIL)|\bid=\d+|\brun[s]?/\d+|`[^`]+`|\bmeasured\b|\bverified by\b|\breproduced\b|\bgrep\b|\brg\b|\bls-files\b|\bcheck-ignore\b|\bfind \.|\bwc -l\b|->\s*\d+\s*(hits?|rows?|matches|files?))",
        )
        .expect("citation pattern")
    })
}

fn absence() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(
            r"(?i)(nothing (?:does|checks|reads|surfaces|catches|enforces|prevents|stops|calls|uses)|no (?:gate|test|caller|call site|check|reader|consumer|hook|mechanism|coverage)\b|(?:does|do|did) not exist|doesn't exist|never exist|has no (?:caller|call site|test|reader|consumer|owner)|is not (?:wired|reachable|called|tested|covered|surfaced)|(?:are|is) never (?:surfaced|called|read|checked|reached)|there (?:is|are) no\b|retries forever|loops forever|blocks the queue|only (?:place|site|caller|consumer)\b|nowhere\b|unreachable\b)",
        )
        .expect("absence pattern")
    })
}

fn quantity() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(
            r"(?i)(\b\d[\d,]*\s+of\s+\d[\d,]*\b|\b\d[\d,]*\s*%|\ball (?:of )?(?:the )?\d[\d,]*\b|\bevery (?:one of )?(?:the )?\d[\d,]*\b|\b(?:zero|none) of\b)",
        )
        .expect("quantity pattern")
    })
}

fn attributed() -> &'static Regex {
    static R: OnceLock<Regex> = OnceLock::new();
    R.get_or_init(|| {
        Regex::new(
            r"(?i)(previously said|used to|before this|was false|the grader (?:said|reported|named)|CORRECTED|it turned out|I claimed|I said|registered on a false premise)",
        )
        .expect("attributed pattern")
    })
}

/// The triggers of the claims `audit_claims` found unverified, in order.
fn unverified_triggers(text: &str) -> Vec<String> {
    let lines = pytext::splitlines(text);
    let mut out = Vec::new();
    for (index, line) in lines.iter().enumerate() {
        let found = absence().find(line).or_else(|| quantity().find(line));
        let Some(m) = found else { continue };
        if attributed().is_match(line) {
            continue;
        }
        let (before, after) = (&line[..m.start()], &line[m.end()..]);
        const QUOTES: [char; 5] = ['"', '\'', '`', '\u{201c}', '\u{201d}'];
        if QUOTES
            .iter()
            .any(|q| before.contains(*q) && after.contains(*q))
        {
            continue;
        }
        let end = lines.len().min(index + 3);
        if lines[index..end].iter().any(|l| citation().is_match(l)) {
            continue;
        }
        out.push(m.as_str().to_string());
    }
    out
}

/// `_unverified_claim_note(description)`.
pub fn note(description: &str) -> Option<String> {
    let triggers = unverified_triggers(description);
    if triggers.is_empty() {
        return None;
    }
    let mut set: Vec<String> = triggers.iter().map(|t| t.to_lowercase()).collect();
    set.sort();
    set.dedup();
    Some(format!(
        "{} asserted absence(s) cite nothing ({}). These are claims about the existing system \
         -- run the check and paste what it said, or the claim reads as fact and nothing \
         downstream questions it.",
        triggers.len(),
        set.join(", ")
    ))
}
