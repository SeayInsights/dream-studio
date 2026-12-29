#!/usr/bin/env bash
# Build, replay the vectors and prove the SPARK core.
#   build.sh check   escape check + its self-test (python, no compiler needed)
#   build.sh build   compile the replay driver (cold: removes obj/ first; incr: keeps it)
#   build.sh test    replay vectors.tsv
#   build.sh lib     build the static library that is linked into Rust (libdsspark.a), with
#                    restrictions.adc (No_Secondary_Stack) enforced by the compiler
#   build.sh prove   gnatprove on the whole library project (core + C ABI layer); fails on any
#                    unproved check or warning-hidden check
#   build.sh mutate  flip one validation rule in a copy of the sources and require the replay to
#                    fail (the replay must be able to see a wrong rule)
#   build.sh all     check, build, test, lib, prove, mutate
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
# The replay driver prints with Text_IO, which uses the secondary stack, so it is built with the
# core's No_Secondary_Stack restriction off; the proof and the library below keep it on.
cmd_build() {
  need gprbuild
  [ "${1:-}" = incr ] || rm -rf obj bin
  gprbuild -P vector_driver.gpr -XSPARK_NO_SECONDARY_STACK=off -p -j0
}
cmd_lib() { need gprbuild; rm -rf lib obj/lib; gprbuild -P spark_core_lib.gpr -p -j0; }
cmd_test()  { ./bin/vector_driver.exe vectors.tsv 2>/dev/null || ./bin/vector_driver vectors.tsv; }
cmd_prove() {
  need gnatprove
  gnatprove -P spark_core_lib.gpr --level=4 --prover=cvc5,z3,altergo --timeout=60 -j0 \
    --report=all --checks-as-errors=on --warnings=continue
  sed -n '/Summary of SPARK/,$p' obj/lib/gnatprove/gnatprove.out
}
# Reintroduce a wrong rule in a COPY of the sources (the severity "info" is no longer accepted) and
# require the replay to notice. A replay that still passes would mean the vectors do not exercise
# the rule, and the "proof + replay" pair would be agreeing with itself.
cmd_mutate() {
  need gprbuild
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' RETURN
  cp -R src driver capi spark_core.gpr spark_core_lib.gpr vector_driver.gpr restrictions.adc vectors.tsv "$work/"
  grep -q '(Same (T, "info")' "$work/src/event_gate.ads" || { echo "mutation target not found" >&2; return 3; }
  sed -i.bak 's/(Same (T, "info")/(Same (T, "inf0")/' "$work/src/event_gate.ads"   # -i.bak: GNU and BSD sed
  grep -q '"inf0"' "$work/src/event_gate.ads" || { echo "mutation did not apply" >&2; return 3; }
  (cd "$work" && gprbuild -P vector_driver.gpr -XSPARK_NO_SECONDARY_STACK=off -p -j0 -q)
  if (cd "$work" && { ./bin/vector_driver.exe vectors.tsv 2>/dev/null || ./bin/vector_driver vectors.tsv; } >"$work/replay.out"); then
    echo "MUTATION SURVIVED: the replay passed with a broken severity rule" >&2
    return 1
  fi
  grep -E "^FAIL" "$work/replay.out" | head -3
  echo "mutation caught: the replay fails when a validation rule is wrong"
}
case "${1:-all}" in
  check) cmd_check ;;
  build) shift || true; cmd_build "${1:-}" ;;
  test)  cmd_test ;;
  lib)   cmd_lib ;;
  prove) cmd_prove ;;
  mutate) cmd_mutate ;;
  all)   cmd_check; cmd_build; cmd_test; cmd_lib; cmd_prove; cmd_mutate ;;
  *) echo "usage: build.sh check|build|test|lib|prove|mutate|all" >&2; exit 2 ;;
esac
