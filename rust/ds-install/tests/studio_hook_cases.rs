//! The commands and answers `tests/unit/health/test_studio_hook_command.py` runs through
//! `core/health/studio_hook_command.py`, run through the port.

use ds_install::studio_hook::is_studio_hook_command;
use serde_json::Value;

const CASES: &str = include_str!("../../../tests/unit/health/studio_hook_cases.json");

#[test]
fn every_command_is_judged_as_python_judges_it() {
    let cases: Vec<Value> = serde_json::from_str(CASES).expect("the cases are JSON");
    assert!(cases.len() >= 50, "the cases file lost its cases");
    let mut wrong = vec![];
    for case in &cases {
        let command = case["command"].as_str().unwrap();
        let windows = case["windows"].as_bool().unwrap();
        let studio = case["studio"].as_bool().unwrap();
        if is_studio_hook_command(command, windows) != studio {
            wrong.push(format!(
                "{} (windows: {windows}): want {studio}, {}",
                command,
                case["why"].as_str().unwrap()
            ));
        }
    }
    assert!(
        wrong.is_empty(),
        "{} commands judged differently:\n{}",
        wrong.len(),
        wrong.join("\n")
    );
}
