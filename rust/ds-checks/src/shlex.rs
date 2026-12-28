//! `shlex.split(s)` as Python 3.12 runs it: POSIX mode, `whitespace_split`, no comments.
//!
//! `cmd: <command>` TEST-CHECKs are split with it, so the argv the port runs has to be the one
//! Python would run. This is the `read_token` state machine of `shlex.shlex` with the settings
//! `split` gives it (whitespace ` \t\r\n`, escape `\`, quotes `'` and `"`, only `"` honours an
//! escape, no punctuation characters), compared with `shlex.split` on a generated corpus in
//! `tests/shlex_parity.rs`.

/// What a state of the machine is: between tokens (`Space`), in a word (`Word`), in a quoted
/// run (`Quote`, the quote character), or just after an escape (`Escape`, the character that was
/// being read when it appeared: `a` for a word or the quote).
#[derive(Clone, Copy, PartialEq)]
enum State {
    Space,
    Word,
    Quote(char),
    Escape(char),
    End,
}

const WHITESPACE: [char; 4] = [' ', '\t', '\r', '\n'];

fn is_quote(c: char) -> bool {
    c == '\'' || c == '"'
}

/// `shlex.split(s)`. The error text is Python's `ValueError` message.
pub fn split(s: &str) -> Result<Vec<String>, String> {
    let mut chars = s.chars();
    let mut state = State::Space;
    let mut out = Vec::new();
    loop {
        match read_token(&mut chars, &mut state)? {
            Some(token) => out.push(token),
            None => return Ok(out),
        }
    }
}

/// One call of `shlex.read_token`: `None` is the end of input (`eof` in POSIX mode).
fn read_token(
    chars: &mut std::str::Chars<'_>,
    state: &mut State,
) -> Result<Option<String>, String> {
    let mut token = String::new();
    let mut quoted = false;
    // The state to return to after an escape: ' ' (initial), 'a' (word) or the quote itself.
    let mut escaped_state = State::Space;
    loop {
        let next = chars.next();
        match *state {
            State::End => break,
            State::Space => match next {
                None => {
                    *state = State::End;
                    break;
                }
                Some(c) if WHITESPACE.contains(&c) => {
                    if !token.is_empty() || quoted {
                        break;
                    }
                }
                Some('\\') => {
                    escaped_state = State::Word;
                    *state = State::Escape('\\');
                }
                Some(c) if is_quote(c) => *state = State::Quote(c),
                Some(c) => {
                    token.push(c);
                    *state = State::Word;
                }
            },
            State::Quote(q) => {
                quoted = true;
                match next {
                    None => return Err("No closing quotation".into()),
                    Some(c) if c == q => *state = State::Word,
                    Some('\\') if q == '"' => {
                        escaped_state = State::Quote(q);
                        *state = State::Escape('\\');
                    }
                    Some(c) => token.push(c),
                }
            }
            State::Escape(esc) => match next {
                None => return Err("No escaped character".into()),
                Some(c) => {
                    // Within quotes only the quote itself or the escape may be escaped; any other
                    // character keeps the backslash.
                    if let State::Quote(q) = escaped_state {
                        if c != q && c != esc {
                            token.push(esc);
                        }
                    }
                    token.push(c);
                    *state = escaped_state;
                }
            },
            State::Word => match next {
                None => {
                    *state = State::End;
                    break;
                }
                Some(c) if WHITESPACE.contains(&c) => {
                    *state = State::Space;
                    if !token.is_empty() || quoted {
                        break;
                    }
                }
                Some(c) if is_quote(c) => *state = State::Quote(c),
                Some('\\') => {
                    escaped_state = State::Word;
                    *state = State::Escape('\\');
                }
                Some(c) => token.push(c),
            },
        }
    }
    if !quoted && token.is_empty() {
        return Ok(None);
    }
    Ok(Some(token))
}

#[cfg(test)]
mod tests {
    use super::split;

    fn ok(s: &str) -> Vec<String> {
        split(s).unwrap()
    }

    #[test]
    fn splits_on_whitespace_and_honours_quotes() {
        assert_eq!(ok("pytest -q tests/x.py"), ["pytest", "-q", "tests/x.py"]);
        assert_eq!(ok("a  'b c'\t\"d e\"\nf"), ["a", "b c", "d e", "f"]);
        assert_eq!(ok("ab'cd'\"ef\"gh"), ["abcdefgh"]);
        assert_eq!(ok("''"), [""]);
        assert!(ok("   ").is_empty());
    }

    #[test]
    fn escapes_follow_the_posix_rules() {
        assert_eq!(ok(r"a\ b"), ["a b"]);
        assert_eq!(ok(r#""a\"b""#), [r#"a"b"#]);
        assert_eq!(ok(r#""a\\b""#), [r"a\b"]);
        assert_eq!(ok(r#""a\nb""#), [r"a\nb"]);
        assert_eq!(ok(r"'a\nb'"), [r"a\nb"]);
    }

    #[test]
    fn unterminated_input_is_python_s_value_error() {
        assert_eq!(split("'abc").unwrap_err(), "No closing quotation");
        assert_eq!(split(r"abc\").unwrap_err(), "No escaped character");
        assert_eq!(split(r#""abc\"#).unwrap_err(), "No escaped character");
    }
}
