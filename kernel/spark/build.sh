#!/usr/bin/env bash
# Build, replay the vectors and prove the SPARK core.
#   build.sh check   escape check + its self-test (python, no compiler needed)
#   build.sh build   compile the replay driver (cold: removes obj/ first; incr: keeps it)
#   build.sh test    replay vectors.tsv
#   build.sh prove   gnatprove on the core; fails on any unproved check or warning-hidden check
#   build.sh all     check, build, test, prove
# The toolchain is found under $SPARK_TOOLCHAIN (a directory whose subdirectories each have a
# bin/); PATH is changed for this script only.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
PY="${PYTHON:-python}"
if [ -n "${SPARK_TOOLCHAIN:-}" ]; then
  for b in "$SPARK_TOOLCHAIN"/*/bin "$SPARK_TOOLCHAIN"/*/*/bin; do
    [ -d "$b" ] && PATH="$b:$PATH"
  done
  export PATH
fi
need() { command -v "$1" >/dev/null || { echo "missing tool: $1 (set SPARK_TOOLCHAIN)" >&2; exit 3; }; }

cmd_check() { "$PY" -I check_no_escapes.py --self-test; }
cmd_build() { need gprbuild; [ "${1:-}" = incr ] || rm -rf obj bin; gprbuild -P vector_driver.gpr -p -j0; }
cmd_test()  { ./bin/vector_driver.exe vectors.tsv 2>/dev/null || ./bin/vector_driver vectors.tsv; }
cmd_prove() {
  need gnatprove
  gnatprove -P spark_core.gpr --level=4 --prover=cvc5,z3,altergo --timeout=60 -j0 \
    --report=all --checks-as-errors=on --warnings=continue
  cat obj/core/gnatprove/gnatprove.out | sed -n '/Summary of SPARK/,$p'
}
case "${1:-all}" in
  check) cmd_check ;;
  build) shift || true; cmd_build "${1:-}" ;;
  test)  cmd_test ;;
  prove) cmd_prove ;;
  all)   cmd_check; cmd_build; cmd_test; cmd_prove ;;
  *) echo "usage: build.sh check|build|test|prove|all" >&2; exit 2 ;;
esac
