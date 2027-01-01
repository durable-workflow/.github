# Shared checks

These checks run the published Server and SDKs together. They find what the tests of a single
repository can't: two SDKs that disagree, or a worker that doesn't survive a lost connection.

To change something in one repository, you rarely need them. Start with
[which tests a change has to pass](../CONTRIBUTING.md#which-tests-a-change-has-to-pass).

## Run a check

You need Docker with Compose, Python 3.11 or newer and a checkout of this repository. The polyglot checks also need
Node.js.

| Check | What it finds | Run it from the top folder |
| --- | --- | --- |
| [Worker resilience](worker-resilience/README.md) | A worker that stops, or loses an activity, when the Server refuses a request or its token, or goes away | `python3 conformance/worker-resilience/run.py` |
| [Codec differential](codec-differential/README.md) | Two SDKs that read the same encoded value differently | `python3 conformance/codec-differential/run.py --server-fixtures ../server/tests/Fixtures` |
| [Cancellation matrix](cancellation-matrix/README.md) | A cancellation that a workflow sees twice, or that skips its cleanup | `python3 conformance/cancellation-matrix/run.py`, with a Server and a worker |
| [Raw protocol](raw-protocol/README.md) | A Server that behaves differently from its documentation | `python3 -I conformance/raw-protocol/run.py --image <Server image>` |
| [Polyglot](polyglot/README.md) | Workflows, activities, child workflows, timers and updates that fail when two languages work together | `conformance/polyglot/scripts/polyglot.sh`, or one of the `sdk-*.sh` scripts next to it |

Each page explains the options, the report and how to remove what the check started. The polyglot
scripts use the versions in
[`qualified-artifact-tuple.json`](polyglot/qualified-artifact-tuple.json).

CI runs the checks on pull requests that change them. A release that doesn't pass yet is listed as a
known failure, with the issue that fixes it.

## Check an SDK before its release

[`release-suites.yml`](../.github/workflows/release-suites.yml) runs every check that an SDK version has to pass, and
ends with one result. Start it with the commit that gets the tag:

```bash
gh workflow run release-suites.yml -R durable-workflow/.github -f sdk=go -f sdk_source=<commit>
```

For Python and TypeScript, the source can also be `<run>:<SHA-256>`: the package with that checksum from a
release-candidate run of the SDK's repository. Every single check takes the same two inputs.

Each job names the version and the source that it installed. The result is red unless all of them name this one.

A known failure that the new version no longer has isn't an error. The result lists it, and its entry goes together
with the change of the pin. To move the pin after the release, or to run a check locally with another version, use
[`use_sdk.py`](use_sdk.py):

```bash
python3 -I conformance/use_sdk.py go 1.35.0
```

## Cases for the tests of an SDK

These folders hold cases as JSON files. The SDKs use them in their own tests.

| Folder | What the cases say |
| --- | --- |
| [`argument-comparison`](argument-comparison/README.md) | When replay counts a step's arguments as changed |
| [`async-ordering`](async-ordering/README.md) | In which order concurrent steps are recorded |
| [`continued-runs`](continued-runs/README.md) | Runs from the release before, which every SDK must go on with after an upgrade |
| [`cross-release-replay`](cross-release-replay/README.md) | Histories of the newest release of each SDK, which the next one must still replay |
| [`exported-histories`](exported-histories/README.md) | Files that the Server exports, which every SDK must accept |
| [`failures`](failures/README.md) | Which fields a failure keeps on its way between languages |
| [`lifecycle`](lifecycle/README.md) | What a worker does when it starts, stops or loses a lease |
| [`parallel-groups`](parallel-groups/README.md) | What happens to a group of steps when one of them fails |
| [`payload-protection`](payload-protection/README.md) | How encrypted values are written |
| [`payloads`](payloads/README.md) | Values that one language can write and another could misread |
| [`recorded-ends`](recorded-ends/README.md) | When a replay test counts the end of a run as changed |
| [`versioning`](versioning/README.md) | What `patched` answers in new and in old runs |

## Checks for a Server release

- [Release and promotion of a Server](https://github.com/durable-workflow/server/blob/main/docs/native-release-promotion.md)
  says which checks a Server image must pass.
- [`command-keys`](command-keys/README.md) loses the answer of a request on purpose, so that you can see
  whether a repeated command has its effect once.
- [`single-region-failover-published-artifacts.sh`](https://github.com/durable-workflow/server/blob/main/scripts/conformance/single-region-failover-published-artifacts.sh)
  stops a Server node and the database. `--help` lists its settings.
- [Operator diagnosis drill](operator-diagnosis.md): can somebody find out why a workflow is stuck, with
  only what we publish?

[`cancellation`](cancellation/) shows how other workflow engines cancel a run, as a comparison.
