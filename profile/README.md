# Durable Workflow

**Durable execution for Go, PHP, Python, Rust and TypeScript.**

Durable Workflow gives you workflow semantics without a cluster, a gRPC/Protobuf
toolchain, or FFI-wrapped SDKs. You can self-host the Server in minutes and
write a protocol-compliant worker in any language over plain HTTP.

[Server quickstart](https://durable-workflow.com/docs/quickstart/) ·
[HTTP worker protocol](https://github.com/durable-workflow/server/blob/main/resources/platform-protocol-specs/worker-protocol-api.openapi.yaml)

Durable Workflow keeps long-running application code moving through process
restarts, retries, timers, and human input. Workflows and activities are written
in ordinary application code while the runtime records history and resumes work
without repeating completed steps.

[Documentation](https://durable-workflow.com/) |
[Sample App](https://github.com/durable-workflow/sample-app) |
[Self-hosted Server](https://github.com/durable-workflow/server) |
[GitHub Sponsors](https://github.com/sponsors/durable-workflow)

## First-party SDKs

| Language | Guide and API reference | Source | Package |
| --- | --- | --- | --- |
| Go | [go.durable-workflow.com](https://go.durable-workflow.com/) | [`sdk-go`](https://github.com/durable-workflow/sdk-go) | [`go.durable-workflow.com/sdk`](https://pkg.go.dev/go.durable-workflow.com/sdk) |
| PHP | [php.durable-workflow.com](https://php.durable-workflow.com/) | [`sdk-php`](https://github.com/durable-workflow/sdk-php) | [`durable-workflow/sdk`](https://packagist.org/packages/durable-workflow/sdk) |
| Python | [python.durable-workflow.com](https://python.durable-workflow.com/) | [`sdk-python`](https://github.com/durable-workflow/sdk-python) | [`durable-workflow`](https://pypi.org/project/durable-workflow/) |
| Rust | [rust.durable-workflow.com](https://rust.durable-workflow.com/) | [`sdk-rust`](https://github.com/durable-workflow/sdk-rust) | [`durable-workflow`](https://crates.io/crates/durable-workflow) |
| TypeScript | [typescript.durable-workflow.com](https://typescript.durable-workflow.com/) | [`sdk-typescript`](https://github.com/durable-workflow/sdk-typescript) | [`@durable-workflow/sdk`](https://www.npmjs.com/package/@durable-workflow/sdk) |

The SDKs share workflow and activity type names, task queues, namespaces, and a
portable Avro value protocol. A workflow in one language can dispatch an
activity to a worker in another.

## Runtime capabilities

- Durable workflows and activities with retries, timeouts, and heartbeats
- Timers, schedules, signals, queries, and updates
- Child workflows, sagas, cancellation, and continue-as-new
- Namespaces, search attributes, memo, and workflow history
- UI for operational visibility and control
- [`CLI`](https://github.com/durable-workflow/cli) for command-line operation

Start with the [documentation](https://durable-workflow.com/docs/introduction/) or
open the [Sample App](https://github.com/durable-workflow/sample-app) for examples.
