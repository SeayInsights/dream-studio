//! The commands and answers `tests/unit/health/test_studio_hook_command.py` runs through
//! `core/health/studio_hook_command.py`, run through the port. A case may name a config root and
//! the files that exist (a table, so no case reads the machine): a file is its text, or
//! `{"unreadable": true}` when it is there and cannot be read; one that is not listed is gone.

use std::collections::HashMap;

use ds_install::studio_hook::{is_studio_hook_command, read_head, Head};
use serde_json::Value;

const CASES: &str = include_str!("../../../tests/unit/health/studio_hook_cases.json");

#[test]
fn every_command_is_judged_as_python_judges_it() {
    let cases: Vec<Value> = serde_json::from_str(CASES).expect("the cases are JSON");
    assert!(cases.len() >= 300, "the cases file lost its cases");
    let mut wrong = vec![];
    for case in &cases {
        let command = case["command"].as_str().unwrap();
        let windows = case["windows"].as_bool().unwrap();
        let studio = case["studio"].as_bool().unwrap();
        let claude_dir = case["claude_dir"].as_str();
        let files: HashMap<String, Head> = case["files"]
            .as_object()
            .map(|m| {
                m.iter()
                    .map(|(k, v)| {
                        let head = match v.as_str() {
                            Some(text) => Head::Text(text.to_string()),
                            None => {
                                assert_eq!(v["unreadable"], true, "a file is text or unreadable");
                                Head::Unreadable
                            }
                        };
                        (k.clone(), head)
                    })
                    .collect()
            })
            .unwrap_or_default();
        let head_of = |path: &str| files.get(path).cloned().unwrap_or(Head::Gone);
        if is_studio_hook_command(command, windows, claude_dir, &head_of) != studio {
            wrong.push(format!(
                "{command:?} (windows: {windows}): want {studio}, {}",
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

/// The default reader tells a name that is not there from a file that is there and cannot be
/// shown to be Studio's, and never opens anything that could block.
mod real_files {
    use super::*;
    use std::fs;
    use std::io::Write;

    const SIGNED: &str = "\"\"\"Spool emitter for Claude Code hooks.\"\"\"\n";

    fn judged(dir: &std::path::Path) -> bool {
        let root = dir.to_string_lossy().replace('\\', "/");
        let command = format!("python {root}/hooks/run.py Stop");
        is_studio_hook_command(&command, cfg!(windows), Some(&root), &read_head)
    }

    fn hooks_dir(dir: &std::path::Path) -> std::path::PathBuf {
        let hooks = dir.join("hooks");
        fs::create_dir_all(&hooks).unwrap();
        hooks
    }

    #[test]
    fn a_missing_file_is_gone_and_a_user_file_is_kept() {
        let tmp = tempfile::tempdir().unwrap();
        let hooks = hooks_dir(tmp.path());
        let path = hooks.join("run.py");
        assert_eq!(read_head(&path.to_string_lossy()), Head::Gone);
        assert!(
            judged(tmp.path()),
            "a missing file is judged by its name and place"
        );
        fs::write(&path, "print('mine')\n").unwrap();
        assert!(!judged(tmp.path()));
        fs::write(&path, SIGNED).unwrap();
        assert!(judged(tmp.path()));
    }

    #[test]
    fn a_missing_directory_on_the_way_is_gone() {
        let tmp = tempfile::tempdir().unwrap();
        let file = tmp.path().join("no").join("hooks").join("run.py");
        assert_eq!(read_head(&file.to_string_lossy()), Head::Gone);
        let blocker = tmp.path().join("plain");
        fs::write(&blocker, "x").unwrap();
        assert_eq!(
            read_head(&blocker.join("run.py").to_string_lossy()),
            Head::Gone
        );
    }

    #[test]
    fn a_path_the_system_cannot_spell_is_unreadable_not_gone() {
        assert_eq!(read_head("hooks/\0/run.py"), Head::Unreadable);
    }

    #[test]
    fn a_directory_named_run_py_is_unreadable_and_kept() {
        let tmp = tempfile::tempdir().unwrap();
        let app = hooks_dir(tmp.path()).join("run.py");
        fs::create_dir_all(&app).unwrap();
        fs::write(app.join("__main__.py"), "print('an app')\n").unwrap();
        assert_eq!(read_head(&app.to_string_lossy()), Head::Unreadable);
        assert!(!judged(tmp.path()));
    }

    #[test]
    fn a_dangling_link_is_unreadable_and_kept() {
        let tmp = tempfile::tempdir().unwrap();
        let link = hooks_dir(tmp.path()).join("run.py");
        #[cfg(unix)]
        let made = std::os::unix::fs::symlink(tmp.path().join("nope.py"), &link).is_ok();
        #[cfg(windows)]
        let made = std::os::windows::fs::symlink_file(tmp.path().join("nope.py"), &link).is_ok();
        if !made {
            return; // no right to make a link here
        }
        assert_eq!(read_head(&link.to_string_lossy()), Head::Unreadable);
        assert!(!judged(tmp.path()));
    }

    #[test]
    fn the_head_is_bounded() {
        let tmp = tempfile::tempdir().unwrap();
        let path = hooks_dir(tmp.path()).join("run.py");
        let mut file = fs::File::create(&path).unwrap();
        file.write_all(&vec![b'a'; 3 * 1024 * 1024]).unwrap();
        drop(file);
        match read_head(&path.to_string_lossy()) {
            Head::Text(text) => assert_eq!(text.len(), 4096),
            other => panic!("a large regular file reads as text, not {other:?}"),
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_pipe_is_unreadable_and_is_never_opened() {
        let tmp = tempfile::tempdir().unwrap();
        let path = hooks_dir(tmp.path()).join("run.py");
        let made = ds_golden::hermetic::command("mkfifo").arg(&path).status();
        if !matches!(made, Ok(s) if s.success()) {
            return;
        }
        assert_eq!(read_head(&path.to_string_lossy()), Head::Unreadable);
        assert!(!judged(tmp.path()));
    }

    #[cfg(unix)]
    #[test]
    fn a_file_that_cannot_be_read_is_unreadable_and_kept() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let path = hooks_dir(tmp.path()).join("run.py");
        fs::write(&path, SIGNED).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o000)).unwrap();
        if fs::File::open(&path).is_ok() {
            return; // the reader is root: permissions do not stop it
        }
        assert_eq!(read_head(&path.to_string_lossy()), Head::Unreadable);
        assert!(!judged(tmp.path()));
    }

    #[cfg(windows)]
    #[test]
    fn a_file_another_process_holds_open_is_unreadable_and_kept() {
        use std::os::windows::fs::OpenOptionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let path = hooks_dir(tmp.path()).join("run.py");
        fs::write(&path, SIGNED).unwrap();
        let _held = fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(&path)
            .unwrap();
        assert_eq!(read_head(&path.to_string_lossy()), Head::Unreadable);
        assert!(!judged(tmp.path()));
    }
}
