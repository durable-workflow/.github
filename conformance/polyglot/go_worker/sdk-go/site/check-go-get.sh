#!/usr/bin/env bash
# Resolve the vanity import paths with the go command against a built site.
#
#   site/check-go-get.sh SITE_DIR
#
# go.durable-workflow.com must resolve to 127.0.0.1 (an /etc/hosts entry or
# `docker run --add-host`), and port 80 must be free. The go command reads the
# go-import metadata over HTTP (GOINSECURE) from Python's static file server,
# which redirects directories to their trailing slash like GitHub Pages, and
# clones the repository from GitHub (GOPROXY=direct). Pages served for missing
# paths (404.html) are covered by check_site.py; the static server answers
# those with its own error page.
set -euo pipefail

root=$(cd -- "${1:?Pass the built site directory}" && pwd)
host=go.durable-workflow.com

if [[ "$(python3 -c 'import socket, sys; print(socket.gethostbyname(sys.argv[1]))' "$host")" != 127.0.0.1 ]]; then
  echo "$host must resolve to 127.0.0.1 for this check" >&2
  exit 1
fi

work=$(mktemp -d)
python3 -m http.server 80 --bind 127.0.0.1 --directory "$root" > "$work/server.log" 2>&1 &
server=$!
# The module cache is read-only; go clean removes it before the work directory.
trap 'kill "$server" 2>/dev/null || true; go clean -modcache 2>/dev/null || true; rm -rf "$work"' EXIT
for _ in $(seq 50); do
  python3 -c 'import socket; socket.create_connection(("127.0.0.1", 80), 1).close()' 2>/dev/null && break
  sleep 0.1
done

export GOPROXY=direct GOINSECURE="$host" GOFLAGS=-mod=mod GOTOOLCHAIN=local
export GOPATH="$work/gopath" GOMODCACHE="$work/gopath/pkg/mod" HOME="$work/home"
mkdir -p "$HOME"

# Every published module resolves at the version the site documents.
while IFS=$'\t' read -r path version; do
  resolved=$(go list -m "$path@$version")
  if [[ "$resolved" != "$path $version" ]]; then
    echo "go list -m $path@$version printed '$resolved'" >&2
    exit 1
  fi
  echo "resolved $resolved"
done < <(python3 -c 'import json, sys
for module in json.load(open(sys.argv[1]))["modules"]:
    print(module["path"], module["version"], sep="\t")' "$root/build.json")

# A package path with its own page resolves to the module that contains it.
root_version=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["modules"][0]["version"])' "$root/build.json")
mkdir "$work/consumer"
(
  cd "$work/consumer"
  go mod init example.com/consumer > /dev/null 2>&1
  go get "$host/sdk/workflow@$root_version"
  grep -Eq "^require $host/sdk $root_version( |$)" go.mod
)
echo "resolved $host/sdk/workflow through $host/sdk $root_version"
