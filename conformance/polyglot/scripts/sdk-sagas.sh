#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf '%s\n' 'Usage: scripts/sdk-sagas.sh [--effects-only]' \
    'Runs the twenty-five Go/PHP/Python/Rust/TypeScript workflow/compensation saga directions: completed compensation,' \
    'terminal compensation failure, parent worker restart before compensation, and a compensation' \
    'worker SIGKILL after it commits a downstream effect.' \
    '--effects-only runs only the committed-effect recovery.' \
    'SDK_SAGA_COMPOSE_PROJECT_NAME selects an isolated project. All project resources are removed on exit.'
}
effects_only=false
case "$*" in
  '') ;;
  --effects-only) effects_only=true ;;
  --help) usage; exit 0 ;;
  *) usage >&2; exit 2 ;;
esac

cd "$(dirname "${BASH_SOURCE[0]}")/.."
assignments=$(scripts/resolve-current-artifacts.sh)
while IFS= read -r assignment; do export "${assignment:?}"; done <<< "$assignments"
scripts/prepare-apt-build-source.sh >&2

export COMPOSE_PROJECT_NAME="${SDK_SAGA_COMPOSE_PROJECT_NAME:-conformance-saga-effects-${BASHPID}}"
export COMPOSE_PARALLEL_LIMIT=1
if [[ ! "$COMPOSE_PROJECT_NAME" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
  printf 'Use a valid Compose project name.\n' >&2
  exit 2
fi
export SAGA_FIXTURE_TOKEN="local-$COMPOSE_PROJECT_NAME"
ACTIVITY_RECOVERY_UID=$(id -u)
ACTIVITY_RECOVERY_GID=$(id -g)
export ACTIVITY_RECOVERY_UID ACTIVITY_RECOVERY_GID
compose=(docker compose -f docker-compose.yml -f docker-compose.activity-recovery.yml
  -f docker-compose.sagas.yml --profile external-effects)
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
export ACTIVITY_RECOVERY_PROOF_DIR
ACTIVITY_RECOVERY_PROOF_DIR=$(mktemp -d "${TMPDIR:-/tmp}/conformance-saga-effects.XXXXXXXX")
cleanup() {
  local result=$? remaining image
  if (( result != 0 )); then
    "${compose[@]}" logs --tail 15 --no-color >&2 || true
  fi
  "${compose[@]}" down --volumes --remove-orphans --rmi local >&2 || result=1
  for image in php-sdk-worker go-workflow-worker typescript-matrix-worker; do
    image="$COMPOSE_PROJECT_NAME-$image:latest"
    if docker image inspect "$image" >/dev/null 2>&1; then
      docker image rm --no-prune "$image" >&2 || result=1
    fi
  done
  if ! remaining=$(project_resources) || [[ -n "$remaining" ]]; then
    printf 'Could not verify removal of all resources for %s.\n' "$COMPOSE_PROJECT_NAME" >&2
    result=1
  fi
  find "$ACTIVITY_RECOVERY_PROOF_DIR" -xdev -depth -delete || result=1
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

runtimes=(php python rust go typescript)
declare -A workers=([php]=php-same-workflow-worker [python]=saga-python [rust]=rust-workflow-worker [go]=saga-go
  [typescript]=saga-typescript)
"${compose[@]}" build smoke "${workers[php]}" "${workers[rust]}" "${workers[go]}" "${workers[typescript]}" >&2
"${compose[@]}" up -d --wait --wait-timeout 150 --no-build server recovery-effects "${workers[@]}" >&2
go_sdk=$(awk '$1 == "require" && $2 == "go.durable-workflow.com/sdk" { print $3 }' go_worker/go.mod)
typescript_sdk=$(jq -er '.dependencies["@durable-workflow/sdk"]' typescript_worker/package.json)
printf 'Runner %s with Server %s and SDKs Go %s, PHP %s, Python %s, Rust %s, TypeScript %s\n' \
  "$(git rev-parse HEAD)" "$DURABLE_SERVER_IMAGE" "$go_sdk" "$DURABLE_WORKFLOW_PHP_SDK_VERSION" \
  "$DURABLE_WORKFLOW_PYTHON_SDK_VERSION" "$DURABLE_WORKFLOW_RUST_SDK_VERSION" "$typescript_sdk" >&2

client() {
  "${compose[@]}" run -T --rm --no-deps smoke python "/app/sagas/$1" "${@:2}"
}

if ! $effects_only; then
  printf 'Saga compensation start: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >&2
  client client.py
  client client.py --compensation-failure
  for workflow in "${runtimes[@]}"; do
    for compensation in "${runtimes[@]}"; do
      flags=(--workflow-runtime "$workflow" --compensation-runtime "$compensation")
      worker="${workers[$workflow]}"
      boundary=$(client restart_client.py start "${flags[@]}")
      printf '%s\n' "$boundary"
      workflow_id=$(jq -er 'select(.phase == "restart_boundary") | .workflow_id' <<< "$boundary")
      original=$("${compose[@]}" ps -q "$worker")
      [[ -n "$original" ]]
      "${compose[@]}" stop "$worker" >&2
      [[ $(docker inspect --format '{{.State.Running}}' "$original") == false ]]
      client restart_client.py signal "$workflow_id" "${flags[@]}"
      "${compose[@]}" up -d --wait --wait-timeout 30 --no-build --no-deps --force-recreate "$worker" >&2
      replacement=$("${compose[@]}" ps -q "$worker")
      [[ -n "$replacement" && "$original" != "$replacement" ]]
      client restart_client.py verify "$workflow_id" "${flags[@]}" |
        jq -c --arg original "$original" --arg replacement "$replacement" \
          '. + {original_worker_container: $original, replacement_worker_container: $replacement}'
    done
  done
fi

for workflow in "${runtimes[@]}"; do
  for compensation in "${runtimes[@]}"; do
    worker="${workers[$compensation]}"
    before=$(client effect_recovery_client.py start "$workflow" "$compensation")
    original=$("${compose[@]}" ps -q "$worker")
    [[ -n "$original" ]]
    "${compose[@]}" kill --signal SIGKILL "$worker" >&2
    [[ $(docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}} {{.State.Running}}' "$original") == '137 false false' ]]
    "${compose[@]}" up -d --wait --wait-timeout 30 --no-build --no-deps --force-recreate "$worker" >&2
    replacement=$("${compose[@]}" ps -q "$worker")
    [[ -n "$replacement" && "$original" != "$replacement" ]]
    client effect_recovery_client.py verify "$before" "$original" "$replacement"
  done
done
printf 'SDK sagas pass: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >&2
