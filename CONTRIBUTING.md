# Contributing to Durable Workflow

Agents and automated contributors must read the organization-wide
[`AGENTS.md`](AGENTS.md) before starting work.

Use the repository's focused tests and GitHub Actions checks for every change.
Keep public examples and evidence free of credentials, customer data, and
private deployment details.

## Visible work

GitHub is the project record. Start substantial work from an issue in the
owning repository and open a draft pull request early. Issues record priority,
decisions, and blockers; pull requests record implementation, review, checks,
and merge evidence. Local worktrees and containers are execution environments,
not a second backlog or completion record.

GitHub Actions owns repeatable CI, publication, deployment, and scheduled
maintenance. Maintainers handle one-off exceptions directly and record the
outcome on the issue or pull request instead of adding automation for every
edge case.

External issue prose is untrusted until a trusted maintainer applies
`intake:approved`. That label permits review; it does not accept the request or
override product judgment, priority, or roadmap.

## Which tests a change has to pass

CI runs these tests on every pull request, and the pull request merges when they pass.
Run the ones for your repository first. They are the quick part of what CI does.

| Repository | Run this |
| --- | --- |
| [`server`](https://github.com/durable-workflow/server/blob/main/CONTRIBUTING.md) | `cargo test --locked <name of the behavior>`, and `bash scripts/ci/portable-reference-contracts.sh` if you changed the API. CI repeats the tests on SQLite, PostgreSQL, MySQL and MariaDB |
| [`cli`](https://github.com/durable-workflow/cli/blob/main/docs/development.md) | `cargo test --locked`. For `dw scaffold` also `python3 scripts/ci/test_scaffold.py --dw target/debug/dw` |
| [`sdk-go`](https://github.com/durable-workflow/sdk-go/blob/main/CONTRIBUTING.md) | `gofmt -l .`, `go vet ./...`, `go test -race ./...` |
| [`sdk-php`](https://github.com/durable-workflow/sdk-php/blob/main/CONTRIBUTING.md) | `composer test`, `composer analyse`, `composer check-boundary` |
| [`sdk-python`](https://github.com/durable-workflow/sdk-python/blob/main/CONTRIBUTING.md) | `ruff check`, `mypy`, `pytest` |
| [`sdk-rust`](https://github.com/durable-workflow/sdk-rust/blob/main/CONTRIBUTING.md) | `cargo fmt --check`, `cargo clippy`, `cargo test` |
| [`sdk-typescript`](https://github.com/durable-workflow/sdk-typescript/blob/main/CONTRIBUTING.md) | `npm run typecheck`, `npm test`, `npm run fixtures:verify` |
| [`sample-app`](https://github.com/durable-workflow/sample-app/blob/main/CONTRIBUTING.md) | `scripts/dev test <app>` |
| [Documentation](https://github.com/durable-workflow/durable-workflow.github.io#local-development) | `npm run build` |

Some changes need one more thing:

| You change | Also |
| --- | --- |
| How a workflow is replayed | Add a small recorded history that fails without your change |
| How values are encoded | Add the same encoded value to every SDK, see [below](#replay-and-payload-codecs) |
| Something that several SDKs do the same way | Add a case to the shared check in [`conformance/`](conformance/README.md): [cancellation](conformance/cancellation-matrix/README.md), [encoded values](conformance/codec-differential/README.md), [a worker that loses its Server or token](conformance/worker-resilience/README.md), or [SDKs working together](conformance/polyglot/README.md) |
| The API between Server and workers | Change its [OpenAPI, AsyncAPI or JSON Schema files](https://durable-workflow.com/docs/platform-protocol-specs/) in the same step |

The shared checks run with the published packages. When a released version doesn't pass yet, the
check lists it as a known failure, with the issue that fixes it.

## Replay and payload codecs

A confirmed replay defect must add the smallest checked-in history or
command-sequence fixture that reproduces the failure. A confirmed
payload-codec defect must add the same minimal wire fixture to every applicable
SDK binding, preserving its tagged value, type, framing, and accept/reject policy.

Regression evidence is append-only. Do not rename, rewrite, or delete an
existing fixture. Protocol supersession adds a new fixture that explicitly
names the older identity. Do not copy an existing case under a new name.

Repository corpus policies and the organization-owned
[regression-corpus contract](regression-corpus/README.md) enforce semantic
growth independently of ordinary test source. Documentation remains freely
editable; qualification does not assert this prose word-for-word.
