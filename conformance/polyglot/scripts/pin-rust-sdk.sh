#!/usr/bin/env bash
# Move every Rust SDK pin in the conformance experiments to one published
# crates.io version: the qualified artifact tuple and the Rust worker's Cargo
# manifest and lock file. Run it with cargo on PATH; it only resolves the lock
# file and compiles nothing.
set -euo pipefail

if [[ $# -ne 1 || ! "$1" =~ ^[456]\.[0-9]+\.[0-9]+$ ]]; then
  printf 'Usage: %s <stable 4.x, 5.x or 6.x durable-workflow crate version>\n' "${0##*/}" >&2
  exit 2
fi
version="$1"
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tuple="$repo_root/qualified-artifact-tuple.json"

node - "$tuple" "$version" <<'NODE'
const fs = require('node:fs');
const [path, version] = process.argv.slice(2);
const tuple = JSON.parse(fs.readFileSync(path, 'utf8'));
tuple.artifacts['sdk-rust'] = version;
fs.writeFileSync(path, `${JSON.stringify(tuple, null, 2)}\n`);
NODE

manifest="$repo_root/rust_worker/Cargo.toml"
sed -i.bak -E "s/^durable-workflow = \"[^\"]+\"$/durable-workflow = \"${version}\"/" "$manifest"
rm -f "$manifest.bak"
grep -qx "durable-workflow = \"${version}\"" "$manifest"
cargo update --manifest-path "$manifest" -p durable-workflow --precise "$version"

"$repo_root/scripts/resolve-current-artifacts.sh" | grep -x "DURABLE_WORKFLOW_RUST_SDK_VERSION=${version}"
