# Cross-release replay

[Issue #533](https://github.com/durable-workflow/.github/issues/533) tracks
release qualification across exact SDK versions. Each SDK runs the check
before its publication credential is available.

## Retained corpus

The [manifest](manifest.json) gives the family mapping and rollback window.
Use fixed, synthetic workflow definitions and input. Treat a change to those
definitions or input as a new fixture version. The mappings follow the
[Python golden histories](https://github.com/durable-workflow/sdk-python/tree/main/tests/fixtures/golden_history)
and [embedded PHP golden histories](https://github.com/durable-workflow/workflow/tree/main/tests/Fixtures/V2/GoldenHistory).

| Case | Existing family | Existing scenario and required behavior |
| --- | --- | --- |
| `single-activity` | `activity` | Python `golden.single-activity`, PHP `single-activity`. Consume a recorded activity result. |
| `signal-wait` | `signal-update` | Python `golden.signal-wait` waits for a signal. Embedded PHP uses `signal-activity` and schedules an activity after the signal. |
| `condition-timeout` | `wait-condition` | Python `golden.timeout-wait`. Resolve a durable condition by timeout. |
| `update-wait` | `wait-condition` | Embedded PHP `wait-condition`. Read a committed update to satisfy a durable condition. |
| `version-marker` | `version-marker` | Python `golden.version-marker`, PHP `version-marker`. Select a branch from a recorded version marker. |
| `saga-compensation` | `saga-compensation` | Python `golden.saga-compensation`, PHP `saga-compensation`. Compensate after child failure. |

Each set lives at `sets/<sdk>/<package-key>/<version>/<backend>/`. SDK names
are `go`, `php`, `python`, `rust`, `typescript` and `embedded-php`. The package key is a
stable local directory name, such as `durable-workflow` or
`durable-workflow-laravel` for Rust. The [set manifest](set-manifest.schema.json)
identifies the exact registry name and package. Use the registry's exact
version string as the directory name. Go's module proxy supplies its own
`v` prefix; npm versions have none. The backend is a separate key, such as Native `sqlite` or
embedded `pgsql`.

Keep one original history export per family as `<case>.json`. Reserve
`<case>@<variant>.json` for behavior-flag states. The base filename uses
variant `default`. Add the states when the carrier from
[Workflow #1378](https://github.com/durable-workflow/workflow/issues/1378)
is available. Retain only synthetic data with intact payload envelopes.
Capture diagnostics under neutral fixture paths such as `/app`. Corpus
validation rejects private host paths in exported JSON and controls.
Each set manifest records the archive checksum, source revision, exact
runtime, export checksums and canonical records. A Native manifest names
the published image index. Each published set is immutable.

### Go version-marker family

[Go v0.4.0 version-marker fixtures](families/go/v0.4.0/sqlite/version-marker/golden.json)
record two portable histories from Native Server 3.38.1. Go v0.4.0
authored both markers and a cold Go v0.3.1 worker completed both runs.
The hosted run also checked the opposite direction, including offline
replay in both directions. The fixture lists the exact exports,
expected branches, SDK module checksums, and Server image.

### Go v0.7.0 replay fixtures

The [Go v0.7.0 release replay archive](https://github.com/durable-workflow/sdk-go/releases/download/v0.7.0/go-replay-v0.6.4-v0.7.0.tar.gz)
qualifies both upgrade and rollback with Go v0.6.4 on Native 3.35.1 SQLite.
The retained schema 2 histories cover
[activity](families/go/v0.7.0/sqlite/activity/golden.json),
[signal](families/go/v0.7.0/sqlite/signal-update/golden.json), and
[condition timeout and admitted update](families/go/v0.7.0/sqlite/wait-condition/golden.json).
Each descriptor records the original export digest, the live restart
checkpoint, and the terminal payload checked by offline replay.

### Go v0.8.0 retained set

The [first Go set](sets/go/durable-workflow-sdk/v0.8.0/sqlite/manifest.json)
was recorded by published Go v0.8.0 on Native Server 3.38.3 SQLite. It
retains all six families, their authored decisions and the
reorder-after-restart control. For saga compensation, Go v0.8.0 authored
the terminal child failure and Go v0.7.0 completed the original parent
after restart. [Saga golden fixture](families/go/v0.8.0/sqlite/saga-compensation/golden.json) · [Published saga evidence](https://github.com/durable-workflow/sdk-go/releases/download/v0.8.0/go-saga-v0.7.0-v0.8.0.tar.gz)

### Go v1.0.0 rebaseline set

Go v0.8.1 to v0.35.0 have no retained sets. Their release archives record
activity, signal wait, condition timeout and update wait on Native 3.35.1,
and from v0.21.0 version marker and saga compensation on Native 3.46.0. No
archive holds all six cases on one runtime, so the gap cannot be retained.
The [Go v1.0.0 set](sets/go/durable-workflow-sdk/v1.0.0/sqlite/manifest.json)
records a rebaseline after v0.8.0. Published Go v1.0.0 recorded all six cases
and the reorder-after-restart control on Native Server 3.46.0 SQLite with
turn enrollment, and Go v0.35.0 replayed them offline and resumed them live.
For saga compensation the manifest takes the child's arguments from the
child export.

Evidence: [release replay run](https://github.com/durable-workflow/sdk-go/actions/runs/49037380647) on SDK Go main `f08307e` · [published archive](https://github.com/durable-workflow/sdk-go/releases/download/v1.0.0/go-replay-set-v0.35.0-v1.0.0.tar.gz) (SHA-256 `3c3c2148…85cc`).

From v1.0.0 the Go release replay downloads the predecessor's retained set
at its pinned corpus revision and fails when the set is missing or differs.
[SDK Go #272](https://github.com/durable-workflow/sdk-go/issues/272)

The `families/` directory holds individually verified golden histories
for reader development. A Go release set under `sets/` requires all six
families and the reordered-activity control on the same artifact tuple.
Track the shared reader matrix in [Server #1476](https://github.com/durable-workflow/server/issues/1476)
and Go release replay in [SDK Go #54](https://github.com/durable-workflow/sdk-go/issues/54).

### Go SDK behavior flag reader fixtures

The [Go v0.18.0 reader fixtures](families/go/v0.18.0/sqlite/behavior-flags/observations.json)
retain the unmodified, completed Native 3.46.0 exports for the ordinary,
known-flag, and unknown-flag cases. The receipt identifies the released reader
versions and the exact image. The known flag preserves the recorded timer
delays. Unsupported readers return before invoking workflow code. The
qualification covers reading flags already in history. Production flag authoring
remains gated in [Workflow #1378](https://github.com/durable-workflow/workflow/issues/1378).

### TypeScript 0.1.1 set

The [first TypeScript set](sets/typescript/durable-workflow-sdk/0.1.1/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.1.1`, installed from the npm
registry (tarball SHA-256 `64d47415…4d37`, source
[`v0.1.1`](https://github.com/durable-workflow/sdk-typescript/commit/2230947adb486e0b7fbd56d11a04da6796f9fc88)),
on Native Server 3.68.0 SQLite. It retains all six families and the
reorder-after-restart control, with `predecessor` null. The
[recorder](https://github.com/durable-workflow/sdk-typescript/tree/main/scripts/conformance/release_replay)
follows the Go fixture case for case. Each writer stops before its
checkpoint event, a new process completes the original run, and every
export replays offline to the same result. For the control, a new worker on
the reordered checkpoint and the offline replayer both report the recorded
`schedule_activity` and the replayed `start_timer` at history sequence 6.
npm versions order as SemVer with no prefix, like crates.io and PyPI.

### TypeScript 0.1.2 set

The [TypeScript 0.1.2 set](sets/typescript/durable-workflow-sdk/0.1.2/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.1.2` from the npm registry (tarball
SHA-256 `11bf4aee…f44e`, source
[`v0.1.2`](https://github.com/durable-workflow/sdk-typescript/commit/21f234d20b4ee28b68125bf3d66841085399fa85))
on the same Native Server 3.68.0 image, with predecessor 0.1.1. Its decision
records equal the 0.1.1 set's case for case. The recorder copies the
retained 0.1.1 set at a pinned commit of this repository and fails when the
set is missing, was recorded by another tarball or image, or differs from
its manifest. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. [Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.1.2/release-replay/comparison.json)

### TypeScript 0.2.0 set

The [TypeScript 0.2.0 set](sets/typescript/durable-workflow-sdk/0.2.0/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.2.0` from the npm registry (tarball
SHA-256 `a793a79f…b073`, source
[`v0.2.0`](https://github.com/durable-workflow/sdk-typescript/commit/3047f9bf21d11b7db484d2b46c4dbcf540307254))
on the same Native Server 3.68.0 image, with predecessor 0.1.2. Its decision
records equal the 0.1.2 set's case for case. The recorder copied the
retained 0.1.2 set at `89f99c3` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50633828262)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.2.0/release-replay/comparison.json)

### TypeScript 0.2.1 set

The [TypeScript 0.2.1 set](sets/typescript/durable-workflow-sdk/0.2.1/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.2.1` from the npm registry (tarball
SHA-256 `4faa5f7f…ce08`, source
[`v0.2.1`](https://github.com/durable-workflow/sdk-typescript/commit/b4080824b9a467f35d3b60d27c7004e3598e0eed))
on the same Native Server 3.68.0 image, with predecessor 0.2.0. Its decision
records equal the 0.2.0 set's case for case. The recorder copied the
retained 0.2.0 set at `c278b60` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50655499153)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.2.1/release-replay/comparison.json)

### TypeScript 0.3.0 set

The [TypeScript 0.3.0 set](sets/typescript/durable-workflow-sdk/0.3.0/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.3.0` from the npm registry (tarball
SHA-256 `6bfcbc78…ab01`, source
[`v0.3.0`](https://github.com/durable-workflow/sdk-typescript/commit/5d86801a912cd2262d8dbe7acb450ec7a29c0fc9))
on the same Native Server 3.68.0 image, with predecessor 0.2.1. Its decision
records equal the 0.2.1 set's case for case. The recorder copied the
retained 0.2.1 set at `8665dac` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50704125794)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.3.0/release-replay/comparison.json)

### TypeScript 0.4.0 set

The [TypeScript 0.4.0 set](sets/typescript/durable-workflow-sdk/0.4.0/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.0` from the npm registry (tarball
SHA-256 `4f1ea03e…fc19`, source
[`v0.4.0`](https://github.com/durable-workflow/sdk-typescript/commit/0681d8b6d180bb30b1ce6981d10f67f1b42dbff2))
on the same Native Server 3.68.0 image, with predecessor 0.3.0. Its decision
records equal the 0.3.0 set's case for case. The recorder copied the
retained 0.3.0 set at `b6ed023` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50918025635)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.0/release-replay/comparison.json)

### TypeScript 0.4.1 set

The [TypeScript 0.4.1 set](sets/typescript/durable-workflow-sdk/0.4.1/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.1` from the npm registry (tarball
SHA-256 `7cee7f7e…f749`, source
[`v0.4.1`](https://github.com/durable-workflow/sdk-typescript/commit/11e3721fa18528073d7c2535fba4bfc0bebb2142))
on the same Native Server 3.68.0 image, with predecessor 0.4.0. Its decision
records equal the 0.4.0 set's case for case. The recorder copied the
retained 0.4.0 set at `9d4b2ec` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50939819914)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.1/release-replay/comparison.json)

### TypeScript 0.4.2 set

The [TypeScript 0.4.2 set](sets/typescript/durable-workflow-sdk/0.4.2/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.2` from the npm registry (tarball
SHA-256 `c19cfdfd…1a15`, source
[`v0.4.2`](https://github.com/durable-workflow/sdk-typescript/commit/af939b727ada3cdcb52d2018236b4f5b693b1379))
on the same Native Server 3.68.0 image, with predecessor 0.4.1. Its decision
records equal the 0.4.1 set's case for case. The recorder copied the
retained 0.4.1 set at `1a75075` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50955502785)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.2/release-replay/comparison.json)

### TypeScript 0.4.3 set

The [TypeScript 0.4.3 set](sets/typescript/durable-workflow-sdk/0.4.3/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.3` from the npm registry (tarball
SHA-256 `1de3380c…c974`, source
[`v0.4.3`](https://github.com/durable-workflow/sdk-typescript/commit/7c3ccacd07a6d964eaa34e902e24159fcc02d673))
on the same Native Server 3.68.0 image, with predecessor 0.4.2. Its decision
records equal the 0.4.2 set's case for case. The recorder copied the
retained 0.4.2 set at `e361cf6` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50964071188)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.3/release-replay/comparison.json)

### TypeScript 0.4.4 set

The [TypeScript 0.4.4 set](sets/typescript/durable-workflow-sdk/0.4.4/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.4` from the npm registry (tarball
SHA-256 `68b3fd49…6ac8`, source
[`v0.4.4`](https://github.com/durable-workflow/sdk-typescript/commit/9cc3c37dae9a06b2ee7494969b0f22f49d03254b))
on the same Native Server 3.68.0 image, with predecessor 0.4.3. Its decision
records equal the 0.4.3 set's case for case. The recorder copied the
retained 0.4.3 set at `5d5765b` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50975857139)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.4/release-replay/comparison.json)

### TypeScript 0.4.5 set

The [TypeScript 0.4.5 set](sets/typescript/durable-workflow-sdk/0.4.5/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.5` from the npm registry (tarball
SHA-256 `8c6ae4b3…f10e`, source
[`v0.4.5`](https://github.com/durable-workflow/sdk-typescript/commit/74b5c126494bf1b3f5aa01d2ea95ccfcfb70804f))
on the same Native Server 3.68.0 image, with predecessor 0.4.4. Its decision
records equal the 0.4.4 set's case for case. The recorder copied the
retained 0.4.4 set at `2b14c87` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50986828233)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.5/release-replay/comparison.json)

### TypeScript 0.4.6 set

The [TypeScript 0.4.6 set](sets/typescript/durable-workflow-sdk/0.4.6/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.6` from the npm registry (tarball
SHA-256 `16720661…b1f6`, source
[`v0.4.6`](https://github.com/durable-workflow/sdk-typescript/commit/995d5cc37d73bd4c471504fa8081bf9b0e1d5aca))
on the same Native Server 3.68.0 image, with predecessor 0.4.5. Its decision
records equal the 0.4.5 set's case for case. The recorder copied the
retained 0.4.5 set at `16e08c2` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/50999630368)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.6/release-replay/comparison.json)

### TypeScript 0.4.7 set

The [TypeScript 0.4.7 set](sets/typescript/durable-workflow-sdk/0.4.7/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.7` from the npm registry (tarball
SHA-256 `2c6973d0…8eb6`, source
[`v0.4.7`](https://github.com/durable-workflow/sdk-typescript/commit/8d99e788bbde7d22b782701dba4662ffd293be05))
on the same Native Server 3.68.0 image, with predecessor 0.4.6. Its decision
records equal the 0.4.6 set's case for case. The recorder copied the
retained 0.4.6 set at `2c76d2d` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51010135439)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.7/release-replay/comparison.json)

### TypeScript 0.4.8 set

The [TypeScript 0.4.8 set](sets/typescript/durable-workflow-sdk/0.4.8/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.8` from the npm registry (tarball
SHA-256 `aa1311c0…02a7`, source
[`v0.4.8`](https://github.com/durable-workflow/sdk-typescript/commit/0881d23448cec731f399734d67590c91eb5b6911))
on the same Native Server 3.68.0 image, with predecessor 0.4.7. Its decision
records equal the 0.4.7 set's case for case. The recorder copied the
retained 0.4.7 set at `1088825` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51035066143)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.8/release-replay/comparison.json)

### TypeScript 0.4.9 set

The [TypeScript 0.4.9 set](sets/typescript/durable-workflow-sdk/0.4.9/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.4.9` from the npm registry (tarball
SHA-256 `d44e911b…ba17`, source
[`v0.4.9`](https://github.com/durable-workflow/sdk-typescript/commit/4c44e2e5df4e7dd4a5c67fd7534bf0619fa98224))
on the same Native Server 3.68.0 image, with predecessor 0.4.8. Its decision
records equal the 0.4.8 set's case for case. The recorder copied the
retained 0.4.8 set at `48855a6` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51048039385)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.4.9/release-replay/comparison.json)

### TypeScript 0.5.0 set

The [TypeScript 0.5.0 set](sets/typescript/durable-workflow-sdk/0.5.0/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.0` from the npm registry (tarball
SHA-256 `0cc41c01…851f`, source
[`v0.5.0`](https://github.com/durable-workflow/sdk-typescript/commit/271ed50c0d1a9226e7bc921340f4bd6571e5bc22))
on the same Native Server 3.68.0 image, with predecessor 0.4.9. Its decision
records equal the 0.4.9 set's case for case. The recorder copied the
retained 0.4.9 set at `af0f523` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51064785766)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.0/release-replay/comparison.json)

### TypeScript 0.5.1 set

The [TypeScript 0.5.1 set](sets/typescript/durable-workflow-sdk/0.5.1/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.1` from the npm registry (tarball
SHA-256 `4ebe5d0b…5dc9`, source
[`v0.5.1`](https://github.com/durable-workflow/sdk-typescript/commit/969c195b1bbb73dd26538e89ea69e9c7fe36b614))
on the same Native Server 3.68.0 image, with predecessor 0.5.0. Its decision
records equal the 0.5.0 set's case for case. The recorder copied the
retained 0.5.0 set at `6f8f818` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51086706775)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.1/release-replay/comparison.json)

### TypeScript 0.5.2 set

The [TypeScript 0.5.2 set](sets/typescript/durable-workflow-sdk/0.5.2/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.2` from the npm registry (tarball
SHA-256 `22b54990…bdf3`, source
[`v0.5.2`](https://github.com/durable-workflow/sdk-typescript/commit/e35641f73e02a2e2447ab082100fd93f82952db4))
on the same Native Server 3.68.0 image, with predecessor 0.5.1. Its decision
records equal the 0.5.1 set's case for case. The recorder copied the
retained 0.5.1 set at `dcbf36e` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51123707547)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.2/release-replay/comparison.json)

### TypeScript 0.5.3 set

The [TypeScript 0.5.3 set](sets/typescript/durable-workflow-sdk/0.5.3/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.3` from the npm registry (tarball
SHA-256 `203109dc…c0ae`, source
[`v0.5.3`](https://github.com/durable-workflow/sdk-typescript/commit/ec73ab7c5bd64acdab7993eac53f813639f5e269))
on the same Native Server 3.68.0 image, with predecessor 0.5.2. Its decision
records equal the 0.5.2 set's case for case. The recorder copied the
retained 0.5.2 set at `16cb8df` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51140403848)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.3/release-replay/comparison.json)

### TypeScript 0.5.4 set

The [TypeScript 0.5.4 set](sets/typescript/durable-workflow-sdk/0.5.4/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.4` from the npm registry (tarball
SHA-256 `0bb91f4e…1b8f`, source
[`v0.5.4`](https://github.com/durable-workflow/sdk-typescript/commit/e141178241964983d52e5fe9b82f28a5d56eee6b))
on the same Native Server 3.68.0 image, with predecessor 0.5.3. Its decision
records equal the 0.5.3 set's case for case. The recorder copied the
retained 0.5.3 set at `4599404` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51157125406)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.4/release-replay/comparison.json)

### TypeScript 0.5.5 set

The [TypeScript 0.5.5 set](sets/typescript/durable-workflow-sdk/0.5.5/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.5` from the npm registry (tarball
SHA-256 `e0008504…72e0`, source
[`v0.5.5`](https://github.com/durable-workflow/sdk-typescript/commit/73d87d76ca5fb0723486bee558a2a25f03775cb7))
on the same Native Server 3.68.0 image, with predecessor 0.5.4. Its decision
records equal the 0.5.4 set's case for case. The recorder copied the
retained 0.5.4 set at `dfcc753` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51185392953)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.5/release-replay/comparison.json)

### TypeScript 0.5.6 set

The [TypeScript 0.5.6 set](sets/typescript/durable-workflow-sdk/0.5.6/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.6` from the npm registry (tarball
SHA-256 `2c30feb8…6923`, source
[`v0.5.6`](https://github.com/durable-workflow/sdk-typescript/commit/86e86943ae7e28c63f310711dd78394911d4016d))
on the same Native Server 3.68.0 image, with predecessor 0.5.5. Its decision
records equal the 0.5.5 set's case for case. The recorder copied the
retained 0.5.5 set at `115ed0e` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51205119622)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.6/release-replay/comparison.json)

### TypeScript 0.5.7 set

The [TypeScript 0.5.7 set](sets/typescript/durable-workflow-sdk/0.5.7/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.7` from the npm registry (tarball
SHA-256 `5672d9b9…1509`, source
[`v0.5.7`](https://github.com/durable-workflow/sdk-typescript/commit/aee7986a1c744c52d3805e84c22578d3acf13163))
on the same Native Server 3.68.0 image, with predecessor 0.5.6. Its decision
records equal the 0.5.6 set's case for case. The recorder copied the
retained 0.5.6 set at `1e97dca` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51230980368)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.7/release-replay/comparison.json)

### TypeScript 0.5.8 set

The [TypeScript 0.5.8 set](sets/typescript/durable-workflow-sdk/0.5.8/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.5.8` from the npm registry (tarball
SHA-256 `2b291640…6271`, source
[`v0.5.8`](https://github.com/durable-workflow/sdk-typescript/commit/9035a5aa60350adf71756c0a02e818b47f0fa594))
on the same Native Server 3.68.0 image, with predecessor 0.5.7. Its decision
records equal the 0.5.7 set's case for case. The recorder copied the
retained 0.5.7 set at `9af6c4f` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51247597993)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.5.8/release-replay/comparison.json)

### TypeScript 0.6.0 set

The [TypeScript 0.6.0 set](sets/typescript/durable-workflow-sdk/0.6.0/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.6.0` from the npm registry (tarball
SHA-256 `a926648a…8099`, source
[`v0.6.0`](https://github.com/durable-workflow/sdk-typescript/commit/04698457d6c363873d1722c189f48869b9c9c346))
on the same Native Server 3.68.0 image, with predecessor 0.5.8. Its decision
records equal the 0.5.8 set's case for case. The recorder copied the
retained 0.5.8 set at `1aa1ce5` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51264407495)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.6.0/release-replay/comparison.json)

### TypeScript 0.6.1 set

The [TypeScript 0.6.1 set](sets/typescript/durable-workflow-sdk/0.6.1/sqlite/manifest.json)
was recorded by `@durable-workflow/sdk@0.6.1` from the npm registry (tarball
SHA-256 `02f7c0d4…6f72`, source
[`v0.6.1`](https://github.com/durable-workflow/sdk-typescript/commit/33b3091352e9fba57df11454a56cd8f850f4e050))
on the same Native Server 3.68.0 image, with predecessor 0.6.0. Its decision
records equal the 0.6.0 set's case for case. The recorder copied the
retained 0.6.0 set at `669d85e` and verified its tarball, tag commit, image
and export digests. In both directions, each release replayed the other's six
exports offline to the same results, a fresh process of each release
completed the other's runs from the checkpoint with the same decisions and
terminal results, and both reported the retained reorder divergence live and
offline. The same comparison passed on the packed tarball before the tag
([Release candidate run](https://github.com/durable-workflow/sdk-typescript/actions/runs/51283997218)).
[Comparison report](https://github.com/durable-workflow/sdk-typescript/blob/main/conformance/receipts/0.6.1/release-replay/comparison.json)

## Decision record

For each case, `checkpoint_history_sequence` identifies the persisted event
at which the producer stops. Use the one-based sequence from history.
The `decisions` array is in the original order. Each entry has a one-based
decision index, the last history event sequence the decision used and the
ordered authored commands. Skip workflow task deliveries with no commands.
The index counts only command-bearing decisions, including the final
decision. A command records its worker protocol
`command_type`, the original workflow command `sequence`, and the typed
`authored` fields in the set schema. If the runtime command has no authored
sequence, use JSON null. Preserve the sequence of every sequenced command.
Record `complete_workflow`, `fail_workflow` or `continue_as_new` as the
last command with its authored result, failure type or continuation
arguments. The matching `terminal` object states the final status and
`result`, `failure.type` or `arguments`. Record `open_signal_wait` only
where the worker authors such a command. Condition waits use
`open_condition_wait` and, when authored, `resolve_condition_wait`.

Use canonical single-object Value v1 Avro frames for the arguments and
results, including embedded values projected from the engine representation.
Map entry ordering follows the canonical Avro writer. Compare the codec and
the canonical base64 bytes. Compare the authored options as JSON objects.
Use the same units and fields for candidates and predecessors.

The [manifest](manifest.json) enumerates the only runtime identity and
timestamp field names an adapter may remove from observations. This rule
applies to generated metadata, so values with those names inside authored
arguments and options retain their contents. History event sequences,
workflow command sequences, and authored timer durations remain in the
record.

## Release comparison

The rollback window is the closest lower stable version available for the
same registry package. Exclude yanked, deleted and abandoned versions.
Name the exact predecessor and its archive checksum in the set manifest and
the release evidence. Verify the installed predecessor against that identity
and the retained set. A missing or inconsistent set fails the gate. Corpus
validation checks that the named predecessor is lower by registry version
order and that no newer stable retained set lies between the two.
Bootstrap once per package and backend by installing an existing release and
recording its histories. Its set uses null for the predecessor. Go starts
successive-release qualification once two eligible versions exist.

A package whose chain has a gap starts a new chain with a rebaseline set. Its
predecessor is null, and its `rebaseline` names the newest retained set below
it and explains in at least 40 characters why the versions between have no
sets. Validation requires that named set to be retained in the same package
and backend, lower than the new set, and that no other retained set lies
between them. Use a rebaseline only when no release archive in the gap
supports a complete set. The next release compares against the rebaseline set
as usual.

Use one fixed application definition and runtime pin for the release pair.
Run the credential-free gate against the approved candidate archive and an
exact registry install of the predecessor. In both directions, replay the
opposite package's complete exports offline. Separately start live runs on
the producer, stop it after the recorded checkpoint and let a fresh process
from the opposite package continue the original run. Compare both canonical
records from the checkpoint onward, including decisions that have the
checkpoint as their last input event, authored commands and terminal result.
Missing commands, histories or results fail the gate. For embedded
rollback, preserve the database schema created by the candidate. Migrations
within the window must remain additive so the previous package can resume
without a down-migration.

After publication, the SDK owner adds the candidate's approved history set
from that release run. Confirm the registry archive has the qualified
checksum before committing the set. Use that set for the next release.

## Fixture transitions

The set manifest's optional `fixture_version` is a positive integer. Missing
values mean version 1. Fixture versions can increase between a retained set
and its successor. Each version uses the same `<case>.json` names, with
`@variant` reserved for behavior flags.

When a candidate advances the fixture version, run the release comparison
against the retained predecessor using its original fixture and runtime pin.
Also run both exact packages on the new fixture with the same new runtime pin,
including offline replay and cold restart in both directions. Require agreement
in both comparisons before retaining the candidate's new set. The release
evidence records both comparisons. The corpus validator checks the manifest
and the ordering of fixture versions. The SDK release gate verifies the
comparisons and refuses publication if evidence for either is missing.

Retain the candidate's new set at its normal package, version and backend
path and preserve the predecessor's original set. Subsequent releases on the
same fixture version compare directly against the retained predecessor again.

## Reorder after restart

Retain one synthetic control at `controls/reorder-after-restart.json` in
each set. Author an ordered workflow whose first activity result selects an
activity command on one branch and a different command kind on the other.
Record successful completions with distinguishable values and a later
restart checkpoint. In the control, deliver the second completion at the
first recorded command position. Keep the recorded commands and their
sequences. Use the identical altered completion delivery for offline replay
and for the isolated replacement worker, starting it only after the
producer commits the checkpoint and stops. An SDK's fixture driver supplies
the altered history to that worker on its first delivery of the original
checkpointed run. Keep the persisted run and its recorded command positions
intact. The retained control stores the altered offline history and the
expected report alongside it in the manifest.

Require both paths to report `workflow_history_shape_mismatch`, the
history sequence of the recorded decision, its recorded command type and
the replayed command type. The set manifest holds this four-field expected
report. A legitimate change in arrival order for independent activities can
still replay correctly. This control changes the value delivered for an
ordered command, so the next authored command differs.
