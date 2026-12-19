# Codec differential check

This check decodes every Avro payload blob in the shared fixtures with the
published Go, PHP, Python, Rust and TypeScript SDKs. It fails when they
disagree. A decoder that silently accepts bad bytes, or that decodes the same
bytes to a different value, shows up here without anyone writing a new test.
It also runs every blob through an independent reference reader. The
[Codec differential workflow](../../.github/workflows/codec-differential.yml)
runs it on pull requests that change `conformance/`, after merges, and
nightly.

## What it decodes

- **Fixture blobs.** Every JSON file under `conformance/`, the vendored
  [Avro golden vectors](../../tests/fixtures/avro-value-v1/avro-value-v1-golden.json),
  and the Server's `tests/Fixtures` (checked out from Server `main`). A blob is
  any base64 or hex string of bytes that start with the single-object magic
  `c301`, plus every `blob` or `wire_base64` string in an object that declares
  an `error`. Identical blobs are decoded once.
- **Derived probes.** Each well-formed blob is also sent with one zero byte
  appended, without its last byte, with a non-zero base64 padding bit, with a
  trailing newline, and without its `=` padding. No conforming decoder accepts
  any of these.

## What fails the check

- One decoder accepts a blob that another refuses.
- The decoders accept a blob but decode different values. Values compare as
  Avro data: map entries compare by key, so wire order doesn't matter. Doubles
  compare by bit pattern.
- An SDK refuses a blob without its typed codec error.
- A fixture problem found by the validator (below).

Different refusal codes for the same blob and runtime warnings during decoding
are listed in the summary. They don't fail the check.

A known disagreement that is tracked in an issue goes in
[`known-divergences.json`](known-divergences.json). An entry names one derived
probe, or one fixture location, and the SDKs that accept it. Any other SDK
accepting that probe or blob still fails the check. When the fix is released and the SDK refuses the probe, the
summary says the entry no longer matches. Remove it then.

## Fixture validator

[`validate.py`](validate.py) checks the same files without any SDK:

- Every blob is canonical base64 of one complete frame, a plain Value or a
  protected Value, with no bytes left over. A blob in an object that declares
  an `error` must be refused with that code.
- A document whose top-level `fixture_schema` or `schema` names a published
  JSON Schema validates against it. A schema is published when its own
  `fixture_schema` or `schema` property is that `const`.

`tests/test_codec_differential.py` runs the validator over this repository in
the shared contract tests, so a malformed fixture fails every pull request.

## Decoders

Each SDK's decoder is a short program in `drivers/<sdk>`. Its lockfile pins the
published release and the base images are pinned by digest:

| SDK | Driver | Pin |
| --- | --- | --- |
| Go | `drivers/go/main.go` | `go.mod` and `go.sum` |
| PHP | `drivers/php/decode.php` | `composer.lock` |
| Python | `drivers/python/decode.py` | `requirements.txt` with wheel hashes |
| Rust | `drivers/rust/src/main.rs` | `Cargo.lock` |
| TypeScript | `drivers/typescript/decode.mjs` | `package-lock.json` |

A driver reads `{"cases": [{"id", "blob"}]}` and prints one result per case:
`{"id", "accepted": true, "value"}` or `{"id", "accepted": false, "code",
"message"}`. Values use a tagged form, for example `{"long": "7"}`,
`{"double": "401c000000000000"}` (IEEE 754 bits) or `{"map": [["k", value]]}`.
[`avro_frame.py`](avro_frame.py) documents the form. The summary warns when a
pin differs from the [qualified polyglot tuple](../polyglot/qualified-artifact-tuple.json).
Update the driver's lockfile when a new release should be checked.

## Run it locally

You need Docker and Python 3.11 or later with `jsonschema`:

```sh
python3 conformance/codec-differential/run.py --server-fixtures ../server/tests/Fixtures
python3 conformance/codec-differential/validate.py
```

The first run builds the five decoder images. `CARGO_BUILD_JOBS` and `GOFLAGS`
limit build parallelism on a shared machine. The full JSON report is written to
`build/codec-differential/report.json`.
