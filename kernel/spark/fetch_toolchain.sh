#!/usr/bin/env bash
# Download the pinned toolchain, verify SHA-256 and size BEFORE extracting, and unpack it into
# one directory. No installer is run, no PATH or registry change is made.
#   fetch_toolchain.sh <empty-or-new-directory>
# Remove everything again with: rm -rf <directory>
set -euo pipefail
dest="${1:?usage: fetch_toolchain.sh <directory>}"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$dest/download" "$dest/install"
while read -r name sha size url; do
  case "$name" in ''|'#'*) continue ;; esac
  file="$dest/download/$(basename "$url")"
  if [ ! -f "$file" ]; then
    curl --fail --location --silent --show-error --output "$file.part" "$url"
    mv "$file.part" "$file"
  fi
  got_size=$(wc -c < "$file" | tr -d ' ')
  [ "$got_size" = "$size" ] || { echo "SIZE MISMATCH for $name: $got_size != $size" >&2; exit 1; }
  got_sha=$(sha256sum "$file" | cut -d' ' -f1)
  [ "$got_sha" = "$sha" ] || { echo "SHA-256 MISMATCH for $name: $got_sha != $sha" >&2; exit 1; }
  echo "verified $name"
  mkdir -p "$dest/install/$name"
  tar --force-local -xzf "$file" -C "$dest/install/$name"
done < "$here/toolchain.lock"
echo "toolchain unpacked under $dest/install"
