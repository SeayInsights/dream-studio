#!/usr/bin/env bash
# Download the pinned toolchain for this platform, verify SHA-256 and size BEFORE extracting, and
# unpack it into one directory. No installer is run, no PATH or registry change is made.
#   fetch_toolchain.sh <empty-or-new-directory> [platform]
# The platform (linux-x86_64, macos-arm64, windows-x86_64) is detected from uname unless given.
# Remove everything again with: rm -rf <directory>
set -euo pipefail
dest="${1:?usage: fetch_toolchain.sh <directory> [platform]}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

detect() {
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64)                echo linux-x86_64 ;;
    Darwin-arm64|Darwin-aarch64) echo macos-arm64 ;;
    MINGW*-x86_64|MSYS*-x86_64|CYGWIN*-x86_64) echo windows-x86_64 ;;
    *) echo "unsupported platform $(uname -s)-$(uname -m): the pinned toolchain exists for linux-x86_64, macos-arm64 and windows-x86_64 (see toolchain.lock)" >&2; return 1 ;;
  esac
}
platform="${2:-$(detect)}"

sha256_of() {
  if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi
}
# GNU tar (Git Bash, Linux) reads "C:\..." as host:path unless told not to; bsdtar (macOS) has no such flag.
tar_flags=()
[ "$platform" = windows-x86_64 ] && tar_flags=(--force-local)

mkdir -p "$dest/download" "$dest/install"
found=0
while read -r name plat sha size url; do
  case "$name" in ''|'#'*) continue ;; esac
  [ "$plat" = "$platform" ] || continue
  found=$((found + 1))
  file="$dest/download/$(basename "$url")"
  if [ ! -f "$file" ]; then
    curl --fail --location --silent --show-error --retry 3 --output "$file.part" "$url"
    mv "$file.part" "$file"
  fi
  got_size=$(wc -c < "$file" | tr -d ' ')
  [ "$got_size" = "$size" ] || { echo "SIZE MISMATCH for $name: $got_size != $size" >&2; exit 1; }
  got_sha=$(sha256_of "$file")
  [ "$got_sha" = "$sha" ] || { echo "SHA-256 MISMATCH for $name: $got_sha != $sha" >&2; exit 1; }
  echo "verified $name ($platform)"
  mkdir -p "$dest/install/$name"
  tar ${tar_flags[@]+"${tar_flags[@]}"} -xzf "$file" -C "$dest/install/$name"
done < "$here/toolchain.lock"
[ "$found" -gt 0 ] || { echo "toolchain.lock has no rows for platform $platform" >&2; exit 1; }
echo "toolchain unpacked under $dest/install"
