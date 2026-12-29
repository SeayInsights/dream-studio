#!/usr/bin/env bash
# Re-record (or verify) the golden fixtures the Rust parity tests compare against.
#
#   rust/tools/regen-golden.sh           record: run the Python reference, overwrite tests/golden/
#   rust/tools/regen-golden.sh check     run the Python reference and fail if a fixture differs
#
# Needs a Python >= 3.11 that can import the repository (set DS_PYTHON to choose one). A normal
# `cargo test` needs none: it reads the committed fixtures. Re-record when a scenario in a parity
# test changes (the test then fails on a digest mismatch), or when the Python reference
# changes on purpose; review the fixture diff before committing it.
set -euo pipefail

mode="${1:-record}"
case "$mode" in record | check) ;; *)
  echo "usage: $0 [record|check]" >&2
  exit 2
  ;;
esac

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$here/.."
repo="$(cd .. && pwd)"
python="${DS_PYTHON:-python3}"
command -v "$python" >/dev/null 2>&1 || python=python

if [ "$mode" = record ]; then
  # Generated tables the port reads at build time; the tests compare them in check mode.
  (cd "$repo" && "$python" rust/ds-events/tools/gen_routes.py)
  (cd "$repo" && "$python" rust/ds-spool/tools/gen_required_keys.py)
  (cd "$repo" && "$python" rust/ds-analytics/tools/gen_analytics_ddl.py)
  (cd "$repo" && "$python" rust/ds-doors/tools/gen_pricing.py)
fi

DS_GOLDEN="$mode" DS_PYTHON="$python" cargo test \
  -p ds-events -p ds-spool -p ds-authority -p ds-doors -p ds-cmds -p ds-queries -p ds-store -p ds-projections -p ds-analytics -p ds-install \
  --tests -- --test-threads=4

# ds-checks' other parity tests run the live Python themselves; only the main-CI one is golden.
DS_GOLDEN="$mode" DS_PYTHON="$python" cargo test -p ds-checks --test main_ci_parity

# ds-cli: the flag-free `ds-rs ds` reads (pulse, grader profiles, eval baseline, mcp, verified-run
# capabilities) and the ISO-time reader of `pulse`.
DS_GOLDEN="$mode" DS_PYTHON="$python" cargo test -p ds-cli --test local_reads_parity
DS_GOLDEN="$mode" DS_PYTHON="$python" cargo test -p ds-cli --bin ds-rs pulse
