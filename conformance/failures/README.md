# SDK failure envelope fixtures

The [v1 fixture](failure-envelope-v1.json) pins the portable application
failure fields, timeout and cancellation projection, and the outcome to
preserve when shutdown races with reporting. Its
[schema](failure-envelope-v1.schema.json) defines the fixture document.

For each application case, construct the classified application error from
`input`. Apply the ordinary language-native wrappers from innermost to
outermost, then apply any `classified_wrappers` in the same order.
Report the innermost classified type, message and details. Set
`non_retryable` if any classified layer sets it. Outer classified layers
contribute only to `non_retryable`. Cause chains stay local to each SDK.
Compare those fields with `expected`. An expected null details value represents
absence in the failure carrier.

The remote activity report uses `failure.type`, `failure.message`,
`failure.non_retryable`, and optional `failure.details`. The fixture uses
`exception_type` for the normalized portable type. When details are present,
compare the Avro single-object frame byte for byte.
The example uses `long_7` from the
[shared Avro golden vectors](https://github.com/durable-workflow/workflow/blob/29a4ff543c695fa1881ed68fefbd44034598e78a/resources/protocol/avro-value-v1-golden.json).
JSON object order and runtime diagnostics are outside the failure assertion.
See the [Native activity failure fields](https://github.com/durable-workflow/server/blob/3.33.2/rust/src/runtime/activity_failures.rs#L135-L152)
and [frozen history visibility contract](https://github.com/durable-workflow/workflow/blob/29a4ff543c695fa1881ed68fefbd44034598e78a/docs/api-stability.md#failure-payload-visibility).

Each runtime case is a projection of the relevant history fields. Consumers
assert the outcome and the specific timeout kind. An activity lease loss is
handled by the separate worker lifecycle contract.

The shutdown case refers to an application case by ID. It fixes the expected
terminal report once the application outcome has been selected. Real worker
drain and cross-language runs are tracked in
[lifecycle qualification](https://github.com/durable-workflow/.github/issues/536)
and [failure-envelope qualification](https://github.com/durable-workflow/.github/issues/535).
The [installed pairwise runner](pairwise/README.md) binds its Native readback
and SDK catch to the same workflow run.
SDKs classify wrappers before writing the published failure fields. The
proposed cross-process cause carrier has its own
[Server issue](https://github.com/durable-workflow/server/issues/1477).

The shared contract CI job runs
`python -m unittest tests.test_failure_envelope_fixtures`. It checks event
and outcome pairs, case IDs and references, the pinned golden frame, and
coverage of the timeout kinds and wrapped non-retryable behavior.

## Portable activity causes

The [activity causes fixture](activity-failure-causes-v1.json) extends the
existing Avro detail case with two application-authored causes. Use the same
ordered `causes` list on both reports. Configure the named nested type in the
non-retryable policy and use the ordered `attempts` to select the top-level
flag. The first attempt records a retry and the second records the terminal
failure. The encoded byte count uses compact UTF-8 JSON, including the
required escapes in the two messages.

On a qualified Server and SDK pair, compare the cause list in both retained
events, in the receiving workflow, and after portable export, import and cold
replay. Compare the original type, message and Avro detail at the same
boundaries. Use the original v1 fixture for the legacy control. The fixture
provides inputs and expected outcomes for the compatible-reader qualification
in [Server #1477](https://github.com/durable-workflow/server/issues/1477).
The [cause pairing runner](causes/README.md) runs every producer and reader
pair, then cross-SDK export and cold replay, on a Native with cause admission
on. Shared contract CI runs its offline checks in
`tests.test_failure_causes_pairwise`.
