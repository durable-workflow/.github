# SDK failure envelope fixtures

The [v1 fixture](failure-envelope-v1.json) pins the portable application
failure fields, timeout and cancellation projection, and the outcome to
preserve when shutdown races with reporting. Its
[schema](failure-envelope-v1.schema.json) defines the fixture document.

For each application case, construct the classified application error from
`input`. Apply the ordinary language-native wrappers in the listed order,
from innermost to outermost. Report the innermost classified type and message.
A wrapper cannot clear a non-retryable decision. Compare the type, message,
retry flag, and optional details in `expected`. An expected null details
value represents absence in the failure carrier.

The worker request carries `exception_type`, `message`, and `non_retryable`.
History exposes the same portable fields and `exception.details`. When
details are present, compare the Avro single-object frame byte for byte.
The example uses `long_7` from the
[shared Avro golden vectors](https://github.com/durable-workflow/workflow/blob/29a4ff543c695fa1881ed68fefbd44034598e78a/resources/protocol/avro-value-v1-golden.json).
JSON object order and runtime diagnostics are outside the failure assertion.
See the [worker request schema](https://github.com/durable-workflow/server/blob/3.33.2/resources/platform-protocol-specs/worker-protocol-api.openapi.yaml#L4153-L4162)
and [frozen history visibility contract](https://github.com/durable-workflow/workflow/blob/29a4ff543c695fa1881ed68fefbd44034598e78a/docs/api-stability.md#failure-payload-visibility).

Each runtime case is a projection of the relevant history fields. Consumers
assert the outcome and the specific timeout kind. An activity lease loss is
handled by the separate worker lifecycle contract.

The shutdown case refers to an application case by ID. It fixes the expected
terminal report once the application outcome has been selected. Real worker
drain and cross-language runs are tracked in
[lifecycle qualification](https://github.com/durable-workflow/.github/issues/536)
and [failure-envelope qualification](https://github.com/durable-workflow/.github/issues/535).
SDKs classify wrappers before writing the published failure fields. The
proposed cross-process cause carrier has its own
[Server issue](https://github.com/durable-workflow/server/issues/1477).

The shared contract CI job runs
`python -m unittest tests.test_failure_envelope_fixtures`. It checks event
and outcome pairs, case IDs and references, the pinned golden frame, and
coverage of the timeout kinds and wrapped non-retryable behavior.
