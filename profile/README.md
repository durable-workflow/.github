# Durable Workflow

Write a process with many steps as ordinary code. After a crash, a deploy or a
three-day wait, it carries on where it stopped.

```python
@workflow.defn(name="order")
class Order:
    def run(self, ctx, order):
        yield ctx.schedule_activity("charge", [order])
        yield ctx.sleep(3 * 24 * 60 * 60)
        yield ctx.schedule_activity("ship", [order])
```

Stop the worker during the wait and start it again: the order ships on time, and
the customer isn't charged twice.

The Server is one process and a database, and you host it yourself. It records
each finished step. Your code runs in your own workers, which talk to the Server
over plain HTTP.

**[Try it in five minutes](https://github.com/durable-workflow/server#try-it)** ·
[Documentation](https://durable-workflow.com/) ·
[Sample App](https://github.com/durable-workflow/sample-app)

## Pick your language

| Language | Guide and API reference | Source | Package |
| --- | --- | --- | --- |
| Go | [go.durable-workflow.com](https://go.durable-workflow.com/) | [`sdk-go`](https://github.com/durable-workflow/sdk-go) | [`go.durable-workflow.com/sdk`](https://pkg.go.dev/go.durable-workflow.com/sdk) |
| PHP | [php.durable-workflow.com](https://php.durable-workflow.com/) | [`sdk-php`](https://github.com/durable-workflow/sdk-php) | [`durable-workflow/sdk`](https://packagist.org/packages/durable-workflow/sdk) |
| Python | [python.durable-workflow.com](https://python.durable-workflow.com/) | [`sdk-python`](https://github.com/durable-workflow/sdk-python) | [`durable-workflow`](https://pypi.org/project/durable-workflow/) |
| Rust | [rust.durable-workflow.com](https://rust.durable-workflow.com/) | [`sdk-rust`](https://github.com/durable-workflow/sdk-rust) | [`durable-workflow`](https://crates.io/crates/durable-workflow) |
| TypeScript | [typescript.durable-workflow.com](https://typescript.durable-workflow.com/) | [`sdk-typescript`](https://github.com/durable-workflow/sdk-typescript) | [`@durable-workflow/sdk`](https://www.npmjs.com/package/@durable-workflow/sdk) |

A workflow in one language can call an activity in another. For a language that
isn't listed, write a worker against the
[HTTP protocol](https://github.com/durable-workflow/server/blob/main/resources/platform-protocol-specs/worker-protocol-api.openapi.yaml).

## Good to know

- The [Server](https://github.com/durable-workflow/server) runs on SQLite, MySQL
  or PostgreSQL. Its web page, Waterline, shows every run and each of its steps.
- The [`dw` command](https://github.com/durable-workflow/cli) starts, inspects
  and stops workflows from a terminal.
- [Workflow](https://github.com/durable-workflow/workflow) is the package that
  runs workflows inside a Laravel application. New projects use the Server.
- The Server, the SDKs and the tools are open source under the MIT license. If
  they help you, you can [sponsor the work](https://github.com/sponsors/durable-workflow).
