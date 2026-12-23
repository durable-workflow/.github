# Contributing to Durable Workflow

Bug reports, questions and pull requests are welcome.

- **Report a bug or ask for something:** open an issue in the repository it's about. If you
  aren't sure which one, take [`server`](https://github.com/durable-workflow/server/issues/new/choose);
  we move it if needed.
- **Small fixes:** open a pull request directly.
- **Larger changes:** open an issue first, so that you don't build something we can't merge.
- **A security problem:** report it [privately](SECURITY.md), not in an issue.

A maintainer reads a contribution before the checks run on it, so they may start a little later.
Please leave passwords, tokens and customer data out of issues, examples and logs.

Coding agents also follow [`AGENTS.md`](AGENTS.md).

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
