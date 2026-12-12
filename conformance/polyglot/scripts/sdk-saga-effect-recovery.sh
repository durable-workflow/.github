#!/usr/bin/env bash
# Committed-effect compensation recovery only; scripts/sdk-sagas.sh runs the full saga matrix.
set -euo pipefail

if [[ $# != 0 ]]; then
  printf 'Usage: scripts/sdk-saga-effect-recovery.sh\n' >&2
  exit 2
fi
exec "$(dirname "${BASH_SOURCE[0]}")/sdk-sagas.sh" --effects-only
