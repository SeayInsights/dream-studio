# Installation

## Requirements

- Python 3.12+
- Git

## Quick Install

```bash
git clone https://github.com/SeayInsights/dream-studio ~/builds/dream-studio
cd ~/builds/dream-studio

# macOS / Linux
bash install.sh

# Windows (PowerShell)
.\install.ps1
```

The script installs the Python dependencies, then runs
`ds self-install --execute`: it builds Dream Studio from the committed checkout
into `~/.dream-studio` as a versioned app and creates or migrates the authority.
pip needs network access or a warm cache. Running it again upgrades.

## Manual Install

### 1. Install dependencies

```bash
py -m pip install -r requirements.txt
```

For reproducible installs with exact version pinning:
```bash
py -m pip install -r requirements.lock
```

### 2. Install Dream Studio into its home

```bash
py -m interfaces.cli.ds self-install --execute
```

This builds the committed state of the checkout (it refuses a dirty tree) into
`~/.dream-studio/app/<version>-<sha>/venv`. pip fetches the pinned dependencies: the first run needs
network access or a warm pip cache. `--dry-run` in place of `--execute` prints every write first.

It also installs the Rust `ds-rs` binary into `~/.dream-studio/bin`, which the launcher tries
before Python (`ds-rs` answers the commands Rust has, today `ds spool ingest`, and hands every
other command back). It refuses to install without one, naming where it looked. Give it a binary
with `--ds-rs <path>` (or `DS_RS_BIN`), or let it build `rust/target/release/ds-rs` with
`--build-ds-rs` (needs `cargo`; builds the checked-out commit). `--no-ds-rs` installs without it on
purpose: every command then runs in Python, exactly as before. `install.sh` and `install.ps1`
install with whichever binary is already built or named, and otherwise say so and pass `--no-ds-rs`.
`DS_FORCE_PYTHON=1` makes a launcher skip `ds-rs` for one call.

### 3. Put ds on PATH

Add `~/.dream-studio/bin` to PATH, ahead of any older `ds` launcher. `ds.cmd` (Windows) or
`ds` there runs the current app with `--home` pinned. An older `ds.cmd` in `~/.local/bin`
that ran a checkout against this home is rewritten by `self-install` to call it (the
previous file is kept in the install's backup directory); one pinned to another home is left alone.
A `ds.ps1` in `~/.local/bin` is rewritten the same way when it is not the one this version writes: the
current one runs the app's `ds.exe` directly. Passing an argument that contains a newline (such as
`ds files write --content "a<newline>b"`) or piping into `ds` works through `ds.ps1` and `ds.exe`; `cmd.exe`
cuts a command line at its first newline before any `.cmd` launcher runs, so from `cmd.exe` give multi-line
content on stdin instead.

### 4. Verify installation

```bash
ds validate   # DB health check
ds doctor     # installed app and authority health check
```

Both should return status `pass` / `ready: true`.

## Post-Install

Register your first project:
```bash
py -m interfaces.cli.ds project register --name "My Project" --path /path/to/your/project
```

Then run `ds project state` to see where the work stands.

## Updating

```bash
git pull
py -m interfaces.cli.ds self-install --execute
ds doctor
```

`ds self-install --rollback --execute` returns to the previous app.

## Troubleshooting

- `ds doctor` reports a stale install → run `py -m interfaces.cli.ds self-install --execute`
- `ds validate` reports no authority in an installed home → restore it from a backup (`ds --home ~/.dream-studio restore <dir> --execute`); see docs/operations/troubleshooting.md. Never re-create it.
- Module not found errors from a checkout → run from the repo root directory, or use the installed `ds`
