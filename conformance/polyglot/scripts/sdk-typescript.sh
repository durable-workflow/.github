#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf '%s\n' 'Usage: scripts/sdk-typescript.sh' \
    'Runs the TypeScript polyglot scenario against the published Native Server and the published' \
    'Go, PHP, Python and Rust SDKs, with @durable-workflow/sdk installed from npm at the tuple'"'"'s' \
    'sdk-typescript version, which typescript_worker/package.json pins:' \
    '  - the TypeScript client starts the PHP PolyglotWorkflow and the TypeScript PolyglotWorkflow,' \
    '    which calls the Python tally and the Rust receipt;' \
    '  - the Python client starts the TypeScript PolyglotWorkflow;' \
    '  - TypeScript workflows call Go, PHP, Python, Rust and TypeScript binary echo activities, and' \
    '    Go, PHP, Python and Rust workflows call the TypeScript binary echo activity.' \
    'The TypeScript client prints one JSON result with every direction.' \
    'SDK_TYPESCRIPT_COMPOSE_PROJECT_NAME selects an isolated project. All project resources are removed on exit.'
}
case "$*" in
  '') ;;
  --help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac

cd "$(dirname "${BASH_SOURCE[0]}")/.."
assignments=$(scripts/resolve-current-artifacts.sh)
while IFS= read -r assignment; do export "${assignment:?}"; done <<< "$assignments"
scripts/prepare-apt-build-source.sh >&2
DURABLE_WORKFLOW_GO_SDK_VERSION=$(awk '$1 == "require" && $2 == "go.durable-workflow.com/sdk" { sub(/^v/, "", $3); print $3 }' go_worker/go.mod)
export DURABLE_WORKFLOW_GO_SDK_VERSION
[[ "$DURABLE_WORKFLOW_GO_SDK_VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
typescript_pin=$(node -p 'require("./typescript_worker/package.json").dependencies["@durable-workflow/sdk"]')
if [[ "$typescript_pin" != "$DURABLE_WORKFLOW_TYPESCRIPT_SDK_VERSION" ]]; then
  printf 'typescript_worker/package.json pins @durable-workflow/sdk %s; the tuple names %s.\n' \
    "$typescript_pin" "$DURABLE_WORKFLOW_TYPESCRIPT_SDK_VERSION" >&2
  exit 1
fi

export COMPOSE_PROJECT_NAME="${SDK_TYPESCRIPT_COMPOSE_PROJECT_NAME:-conformance-sdk-typescript-${BASHPID}}"
export COMPOSE_PARALLEL_LIMIT=1
if [[ ! "$COMPOSE_PROJECT_NAME" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
  printf 'Use a valid Compose project name.\n' >&2
  exit 2
fi
compose=(docker compose -f docker-compose.yml -f docker-compose.typescript.yml)
project_label="label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"
project_resources() {
  docker container ls -aq --filter "$project_label" &&
    docker network ls -q --filter "$project_label" &&
    docker volume ls -q --filter "$project_label"
}
existing=$(project_resources)
images=$(docker image ls -q --filter "reference=$COMPOSE_PROJECT_NAME-*")
if [[ -n "$existing" || -n "$images" ]]; then
  printf 'Use a new isolated Compose project. %s already has resources.\n' "$COMPOSE_PROJECT_NAME" >&2
  exit 2
fi
cleanup() {
  local result=$? remaining image
  if (( result != 0 )); then
    "${compose[@]}" logs --tail 40 --no-color >&2 || true
  fi
  "${compose[@]}" down --volumes --remove-orphans --rmi local >&2 || result=1
  for image in php-sdk-worker typescript-worker; do
    image="$COMPOSE_PROJECT_NAME-$image:latest"
    if docker image inspect "$image" >/dev/null 2>&1; then
      docker image rm --no-prune "$image" >&2 || result=1
    fi
  done
  if ! remaining=$(project_resources) || [[ -n "$remaining" ]]; then
    printf 'Could not verify removal of all resources for %s.\n' "$COMPOSE_PROJECT_NAME" >&2
    result=1
  fi
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

workers=(
  typescript-workflow-worker typescript-activity-worker go-workflow-worker polyglot-workflow-worker
  php-activity-worker python-workflow-worker python-activity-worker rust-workflow-worker rust-activity-worker
)
# Build one image at a time; the TypeScript client shares the TypeScript
# workers' image and the Python client uses the demo image. A shared host can
# cap the Rust and Go builds with CARGO_BUILD_JOBS and GOFLAGS (-p=N).
build_args=()
[[ -z "${CARGO_BUILD_JOBS:-}" ]] || build_args+=(--build-arg "CARGO_BUILD_JOBS=$CARGO_BUILD_JOBS")
[[ -z "${GOFLAGS:-}" ]] || build_args+=(--build-arg "GOFLAGS=$GOFLAGS")
for service in typescript-workflow-worker go-workflow-worker polyglot-workflow-worker python-workflow-worker \
  python-activity-worker rust-workflow-worker rust-activity-worker demo; do
  "${compose[@]}" build "${build_args[@]}" "$service" >&2
done
"${compose[@]}" up -d --wait --wait-timeout 180 --no-build server "${workers[@]}" >&2
printf 'Runner %s with Server %s and SDKs Go %s, PHP %s, Python %s, Rust %s, TypeScript %s\n' \
  "$(git rev-parse HEAD)" "$DURABLE_SERVER_IMAGE" "$DURABLE_WORKFLOW_GO_SDK_VERSION" \
  "$DURABLE_WORKFLOW_PHP_SDK_VERSION" "$DURABLE_WORKFLOW_PYTHON_SDK_VERSION" \
  "$DURABLE_WORKFLOW_RUST_SDK_VERSION" "$DURABLE_WORKFLOW_TYPESCRIPT_SDK_VERSION" >&2

# The Python client's run goes to the TypeScript client, which checks it again
# and reports it with every other direction.
python_status=0
POLYGLOT_PYTHON_CLIENT_RESULT=$("${compose[@]}" run --rm --no-deps -T demo \
  python /app/scripts/typescript_workflow_client.py) || python_status=$?
export POLYGLOT_PYTHON_CLIENT_RESULT
printf 'Python client exited %s\n' "$python_status" >&2
"${compose[@]}" run --rm --no-deps -T -e POLYGLOT_PYTHON_CLIENT_RESULT typescript-client
printf 'SDK TypeScript polyglot pass: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >&2
