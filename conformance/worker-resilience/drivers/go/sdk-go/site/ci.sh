#!/usr/bin/env bash
# Build and check the site the way the Pages workflows do.
#
#   site/ci.sh OUTPUT_DIR
#
# Runs inside the pinned golang image. Builds doc2go from site/tools unless
# DOC2GO names a binary. Set REQUIRE_ANALYTICS_TOKEN=1 when the build will be
# published. Adds the go.durable-workflow.com -> 127.0.0.1 hosts entry when it
# can (root in the job container); otherwise the caller provides it.
set -euo pipefail

site_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
output_dir=${1:?Pass the Pages output directory}

python3 -B "$site_dir/test_site.py"
if [[ -z "${DOC2GO:-}" ]]; then
  # doc2go at the version and checksums locked in site/tools/go.mod and go.sum.
  DOC2GO="$(mktemp -d)/doc2go"
  go -C "$site_dir/tools" build -mod=readonly -o "$DOC2GO" go.abhg.dev/doc2go
  export DOC2GO
fi
bash "$site_dir/build.sh" "$output_dir"
if [[ "${REQUIRE_ANALYTICS_TOKEN:-}" == 1 ]]; then
  python3 -B "$site_dir/check_site.py" "$output_dir" --require-token
else
  python3 -B "$site_dir/check_site.py" "$output_dir"
fi
if [[ -w /etc/hosts ]] && ! grep -q 'go\.durable-workflow\.com' /etc/hosts; then
  echo '127.0.0.1 go.durable-workflow.com' >> /etc/hosts
fi
bash "$site_dir/check-go-get.sh" "$output_dir"
