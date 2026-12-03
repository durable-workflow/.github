# Cross-release replay

[Issue #533](https://github.com/durable-workflow/.github/issues/533) tracks
release qualification across exact SDK versions. Each SDK runs the check
before its publication credential is available.

## Retained corpus

The [manifest](manifest.json) lists the required replay families and the
rollback window. The families follow the existing
[Python golden histories](https://github.com/durable-workflow/sdk-python/tree/main/tests/fixtures/golden_history)
and [embedded PHP golden histories](https://github.com/durable-workflow/workflow/tree/main/tests/Fixtures/V2/GoldenHistory).
Use fixed, synthetic workflow definitions and input. Treat a change to those
definitions or input as a new fixture version.

| Family | Recorded behavior |
| --- | --- |
| `single-activity` | An activity completes and the workflow consumes the recorded result. |
| `signal-wait` | A recorded signal satisfies a durable wait. |
| `condition-timeout` | A durable condition wait resolves by timeout. |
| `update-wait` | A completed update satisfies a workflow condition. |
| `version-marker` | A recorded version marker selects an authored branch. |
| `saga-compensation` | A failed child causes a compensating activity. |

Place each set in `sets/<sdk>/<version>/`. SDK names are `rust`, `php`,
`python`, `embedded-php` and `go`. Each set contains a `manifest.json` and
one original history export per family, named `<family>.json`. Each release
manifest records the following information.

- SDK version, package identity, artifact SHA-256 and source revision.
- Exact runtime version and image index for a service SDK. The embedded
  package records its backend and version.
- For each family, the export SHA-256, checkpoint, terminal outcome and
  canonical decision fields needed to compare runs.

Keep unredacted payload envelopes for these synthetic histories. Exports must
contain only fixture data. Keep published sets immutable. Add new versions
alongside the older sets so the next release can use the previous package's
recorded history.

## Release comparison

The rollback window is the immediate previous eligible published release.
For stable releases, select the closest lower stable version available in the
package registry. Use the same exact runtime artifact and workflow definitions
for both package versions. Record the candidate archive and the actual
registry install of the predecessor. Go starts the successive-release gate
once two eligible releases exist.

For each family, replay the predecessor's retained export offline with the
candidate. Record and export the candidate's history and replay it offline
with the predecessor. For live qualification, record a persisted, quiescent
checkpoint with the producer, stop that worker, and start a new process with
the opposite package. Both directions must continue the original run to the
same outcome as the corresponding offline replay. Confirm that history enters
and leaves the checkpoint in separate worker processes. Keep the authored
command order, options and values in the comparison. Normalize only runtime
identities and timing fields documented by the runner.

The `reorder-after-restart` control checks delivery of activity completions in
a different order from the recorded shape. Compare the live resumed worker's
classified mismatch with the offline replay result, including the recorded
decision position. A control that completes normally is a failure, as is any
missing family, changed authored decision or differing terminal result.

Keep the evidence with the exact release check so each SDK can identify a
missing or failing direction. The SDK behavior-flag matrix follows
[Workflow #1378](https://github.com/durable-workflow/workflow/issues/1378)
when the flag carrier is available.
