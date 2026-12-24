# Repository Agent Guide

Follow the [Durable Workflow organization-wide agent guide](https://github.com/durable-workflow/.github/blob/main/AGENTS.md).

Repository-specific build and test commands live in this repository's
contributing guide. The organization guide is authoritative for shared
product, issue, security, conformance, and release rules.

Go-specific rules for this repository:

- Run `gofmt -l .`, `go vet ./...` and `go test -race ./...` for changed code,
  on a supported Go release (see CONTRIBUTING.md).
- The core package imports only the standard library and in-module code.
  `scripts/ci/check-dependency-budget.sh` enforces this; never add a
  third-party requirement to this module's `go.mod`.
- The `client` package never imports worker packages.
- Payload codec changes must keep the shared golden vectors and malformed
  frames passing byte for byte.
