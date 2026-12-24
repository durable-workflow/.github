# Contributing

Open an issue before a large change so the design can be agreed first. Within
v1, a change must not break an exported identifier unless its documentation
marks it `Experimental:`.

Run `gofmt -l .` (it must print nothing), `go vet ./...`, focused tests, and
`go test -race ./...` for changed code. Check the dependency budget:

```bash
scripts/ci/check-dependency-budget.sh
```

CI runs the same commands on both supported Go releases, which are the two most
recent major ones. `go.mod` names the older one, and the SDK uses no newer language
feature or standard library API.
The core module has no third-party dependencies. Testing helpers, the analyzer
and OpenTelemetry support belong in their own modules.

Replay and payload-codec fixes also follow the organization
[regression-corpus contract](https://github.com/durable-workflow/.github/tree/main/regression-corpus).
The shared Avro `Value` golden vectors live in `schema/` as an unmodified copy
of the shared fixture. Never edit them here; change the shared fixture first and
copy the new bytes into every official binding. Codec fixes add the same wire
fixture under `testdata/codec-regressions/`. Replay fixes add one minimal
history or command-sequence fixture under `testdata/replay-regressions/`.

Fixtures preserve the value and type, framing, and stable failure policy.
Existing evidence is append-only; protocol evolution adds a new fixture with a
`supersedes` identity. Each new fixture must fail with the base implementation
and pass with the candidate implementation.

## API conventions

- Options are a struct, never a variadic list. An operation that usually needs
  none has a short form and a `WithOptions` form, such as `CallActivity` and
  `CallActivityWithOptions`. New settings are new struct fields.
- Durations are `time.Duration`. Closed sets of Server values are typed strings
  with constants. A newer Server can report a value without a constant.
- `metrics.Recorder` and `payload.Protector` won't gain methods. Later
  capabilities are optional interfaces, detected with a type assertion.
- Names on the wire are explicit. They never come from Go symbols.
- Errors cross process boundaries as data: type, message, retry decision and
  details.

## Releases

Before tagging a core release, move its changelog entries from `[Unreleased]`
to a heading with the version and date. Update the release links and the
`[Unreleased]` comparison in [CHANGELOG.md](CHANGELOG.md).
Use the [release replay procedure](scripts/conformance/release_replay/README.md)
to verify the source and installed-module runs and publish the release.
Create the tag with `release.py --create-tag`, which refuses unless the
cross-release replay passed on the exact commit. The tag gate workflow fails
for any core tag pushed without that evidence.

Companion modules (`workflowtest`, `payloadcrypto`, `otel`, `analyzer` and
`integrations/laravel`) have their own versions. `workflowtest` is v1, and a new
pinned CLI is a minor release. The others stay v0. Each requires a
published core release, never a `replace`, so move its `require` after the
core release is on the module proxy. Record the release under its own
changelog heading, such as `[workflowtest 0.3.0]`, and create an annotated
`<directory>/vX.Y.Z` tag on the merged commit. A companion release that only
follows a new core keeps its own version sequence; it doesn't copy the core's
version.

The Laravel Go integration requires one exact `go.laravel.com` version. The
daily [Laravel Go canary](.github/workflows/laravel-go-canary.yml) tests it
against the newest Laravel Go release on the module proxy. When a newer
release appears, it keeps one tracking issue current and pushes an
`automation/laravel-go-<version>` branch that moves the requirement.
