# SDK payload fixtures

The [Go to PHP map echo fixture](go-php-map-echo-v1.json) covers a Go
map whose keys are strings that PHP can interpret as array indexes. The
[schema](go-php-map-echo-v1.schema.json) defines the fixture document.

1. Construct a Go `map[string]string` from the distinct key-value pairs in
   `input.entries`. Encode it as an Avro activity argument. Compare its
   single-object frame to the named case in the
   [shared Avro golden vectors](https://github.com/durable-workflow/workflow/blob/13c42278251c44b9ae75d83e1fb4b8b3632e0c36/resources/protocol/avro-value-v1-golden.json).
2. Assert that the PHP activity receives an `AvroMapValue` with each original
   string key and value. Return that adapter directly. Converting it to a
   sequential native PHP array would select the Avro array branch.
3. Assert that the PHP result matches the same golden frame. Decode it in Go
   and check its Avro kind and typed map entries.

The frame comparison applies to the argument and result payloads. An
activity protocol that groups arguments in an outer array uses the fixture
map as one item in that array.

The data fixture can be checked at the codec boundary. The live activity
round trip using installed SDKs and a published Server is tracked in
[Workflow #1380](https://github.com/durable-workflow/workflow/issues/1380).

Shared contract CI uses the Apache Avro writer to check the fixture's
entries against the pinned frame. The workflow schema and vectors are
copied byte for byte into the test fixtures from the linked Workflow
commit so the check can run without fetching test data.

## PHP and Rust empty collections

The [PHP and Rust golden fixture](php-rust-empty-collections-v1.json) is one
positional activity argument frame for both caller directions. It carries an
empty list, an explicit empty map, null, a map with keys `"42"` and `"042"`,
and a nested record with all three empty or null shapes. Shared CI computes
the exact bytes with Apache Avro and checks that interchanging the first
three value kinds changes the frame.

- **PHP caller, Rust activity.** The PHP caller supplies its ordinary empty
  array as the first argument. A Rust map-typed parameter accepts it as an
  empty map. The second argument is already a map on the wire. Null stays
  null, and the other arguments retain their keys and nested shapes.
- **Rust caller, PHP activity.** PHP binds the explicit empty map to a
  parameter declared `array` as an empty array. A native array binding uses
  integer key `42` and string key `"042"`. An `AvroMapValue` binding keeps
  both original strings and can echo the map with the same wire identity.

A handler that returns the ordinary PHP empty array emits an Avro list.
Rust's typed map result can read it. When preserving the map branch matters,
keep the decoded `AvroMapValue`. The shared schema, untyped decoding, and
encoding rules stay the same. The fixture records the expected Rust and PHP
bindings and untyped kinds, plus a valid nonempty list that Rust refuses as a
map. Native integration evidence is tracked in
[#529](https://github.com/durable-workflow/.github/issues/529).

## Activity result decode recovery

The [activity result recovery fixture](activity-result-decode-recovery-v1.json)
uses a valid recorded Avro map and two workflow workers with different result
bindings. [Its schema](activity-result-decode-recovery-v1.schema.json) describes
the expected fault and recovery.

The workflow has no user parameters. It schedules one activity that returns
the named map, waits for the activity result, sleeps for one second, and
returns the recovered map. The timer forces a separate workflow task after
the replacement binds the result.

1. Start the workflow and let its activity return the named Avro golden value.
   Claim the next workflow task with a worker whose activity return binding
   expects a long. The callback may catch or ignore the conversion error.
2. Observe the accepted fenced workflow-task failure request to
   `POST /api/worker/workflow-tasks/{taskId}/fail`. The request uses the
   original `lease_owner` and `workflow_task_attempt`. Compare the request
   body's `failure.reason` and integer `failure.sequence` to
   `expected.fault.failure`, and confirm that the sequence names the expected
   event in history. `payload_type_mismatch` identifies a valid Avro value
   that cannot bind to the workflow's declared activity result type. Each
   SDK chooses its own diagnostic type and message. Check that the selected
   run is still waiting and has no terminal outcome.
3. Stop the incompatible worker before the compatible replacement polls. Have
   the replacement process the re-delivered task and finish the timer. Read the
   completed result for the same run ID and compare its recovered map to the
   named Avro golden frame. Count activity invocations and compare the canonical
   history with `expected.recovery.history`.

The first consumer is the [Go Native 3.33.2 control](https://github.com/durable-workflow/sdk-go/pull/22).
Installed SDK coverage and the other payload boundaries are tracked in
[#534](https://github.com/durable-workflow/.github/issues/534).

## Workflow update argument decode and recovery

The [update argument fixture](update-argument-decode-recovery-v1.json)
uses a valid Avro record with one field and three worker configurations.
Its [schema](update-argument-decode-recovery-v1.schema.json) defines the
expected update receipt, task failures and final history.

The workflow opens the fixture's timer on its first task. It returns a map
whose `Value` is set by a successful update at that wait. Both updates receive
the named Avro long as the field of a single input map. The first worker binds
`reject-input` to a handler that expects a map in the field and `record` to a
handler that expects a long. Use a fresh run and no update validator.
The SDK's declared type or converter must refuse the incompatible field
before the handler runs. Cover argument-envelope decode failures in the
per-SDK unit tests, since a conforming Server refuses those envelopes at
admission. Start the two submissions promptly so both outcomes are recorded
within the 10-second timer window and before the timer resume is claimed.

1. Submit `reject-input` while the timer is open. The worker sends one
   `fail_update` on the original workflow-task fence. The update receipt is
   failed and `UpdateCompleted.exception_type` equals
   `update_argument_decode_failed`. Check the fixed SDK message for the
   absence of the caller value and decoder diagnostic. The run stays open
   and the worker sends zero workflow-task faults for this update.
2. Submit `record` and wait for its successful typed outcome. Stop that
   worker before the timer resume is claimed. Have an incompatible
   replacement claim the resumed task with a map binding for `record`.
   Observe the original `lease_owner` and `workflow_task_attempt` in the
   request to `POST /api/worker/workflow-tasks/{taskId}/fail`. Confirm that
   `failure.reason` is `payload_type_mismatch` and the integer sequence
   identifies the successful update's earlier `UpdateAccepted`.
3. Stop the incompatible worker. Give the retried task to a replacement
   whose registry lacks `record`. It sends a fenced
   `update_handler_unavailable` failure at the same sequence. Both faults
   leave the run open and send zero update commands.
4. Stop that worker. Run a compatible replacement with the original long
   binding. It completes the original run. Compare its result field to the
   named Avro golden frame. Check the entire exported history and count one
   successful application. Replay the completed export with the compatible
   registry.

If a registered handler now errors, panics, fails to encode or returns a
different value for the recorded success, check the replay-blocking
`recorded_command_detail_mismatch` on a separate run.

The first consumer is the [Go Native 3.33.2 control](https://github.com/durable-workflow/sdk-go/pull/44).
Installed cross-SDK coverage is tracked in
[#548](https://github.com/durable-workflow/.github/issues/548).

## Recoverable decode faults across workflow boundaries

The [shared history cases](payload-decode-recovery-v1.json) extend the
activity result and committed-update controls to a received signal, a child
result and an external activity result whose object hash differs from its
recorded reference. The [schema](payload-decode-recovery-v1.schema.json)
defines the portable event projection. Each `payload` records the exact
Avro value at the failing event. For `/arguments/0`, place the decoded
golden Value in a one-element argument list. For `/arguments/0/Value`,
place it in the string-keyed record `{"Value": value}` in that list.

In `signal_input` the workflow declares the signal's argument as a map, and the
incompatible worker's code reads it as a long. The signal fits its declaration,
so it stays, and the run waits. Leave the case out for an SDK in which the
declaration is the only type. A signal that doesn't fit its declaration is
rejected instead, and the `unfit.*` programs of the cancellation matrix cover it.
Encode the containing list or argument field using the adapter's existing
signal or update wire contract. The fixture's base64 blob encodes the
projected Value alone. The five cases form the required baseline.
Additional codec-level cases may use a new case ID and an inline payload
with the original declared codec and base64 bytes, omitting `golden_case`
when those bytes cannot be decoded. The repair still names a pinned
golden output.

1. Record the compatible producer's history through the fixture's
   `fault_checkpoint_sequence`. Run an incompatible replacement, or
   substitute the external fixture's `before_repair` object behind the
   recorded reference before the worker fetches it. Both external objects
   contain valid Avro values. The `sha256` and `size_bytes` cover the
   stored UTF-8 base64 text bytes, before base64 decoding.
2. Verify the fenced workflow-task fault uses
   `failure.reason=payload_type_mismatch` and the recorded event's integer
   `failure.sequence`. Report the codec code as `failure.codec_error`
   in the normalized fault, alongside `reason` and `sequence`. The
   binding cases use `value_kind_mismatch` and the external case uses
   `external_payload_sha256_mismatch`. Adapters project from their SDK's
   native failure carrier into this shape. Keep payload values and storage
   locations out of the diagnostic.

   For the external case, Native 3.35.0 uses
   `external_payload_integrity_mismatch` for a stored object that fails
   integrity. An adapter may normalize that Native code to
   `external_payload_sha256_mismatch` only for this case and only with
   [validated evidence](native-external-integrity-evidence-v1.schema.json).
   Keep the original code in `failure.source_codec_error`. Record the
   fetched reference and envelope codec, and independently measure the
   substituted object's length and SHA-256 in `proof`. Use the synthetic
   URI in the evidence after verifying the runtime fetched the registered
   fixture object. Run `python conformance/payloads/verify_native_external_integrity.py evidence.json`
   to check the observed reference, length and digest against the pinned
   history and exact substituted bytes. A generic code without passing
   evidence leaves this normalization case unqualified. SDKs that verify
   the digest themselves report the digest-specific code directly.
   [Native exercise in the Python qualification](https://github.com/durable-workflow/sdk-python/pull/448#issuecomment-7384765325)

3. Exercise two valid attempts while the cause persists. Verify a stale
   attempt cannot settle the current task, the run stays open, and the
   original history prefix remains intact. On Native, use describe to
   assert `workflow_task_retry.available_at` is at least 1,000 ms after
   the first fault, so the second attempt cannot claim earlier. Verify
   `workflow_task_retry.consecutive_fault_count` is 1 and then 2 after
   the respective faults. Live qualification of this control requires a
   released Server with the backoff and describe support tracked in
   [Server #1500](https://github.com/durable-workflow/server/issues/1500)
   and implemented in [Server #1501](https://github.com/durable-workflow/server/pull/1501).
   Embedded PHP uses its explicit replay hold. The run exposes
   `workflow_replay_blocked` liveness, and the failed task exposes
   `replay_blocked: true`. The Server tries the task again by itself, with
   pauses that grow to five minutes. For a decode fault, `workflow_replay_blocked` describes
   task eligibility. Its cause remains `payload_type_mismatch` in operator
   and replay reports.
4. Deploy the compatible worker or restore the original external object
   behind the same reference. A repair tries the task at once.
   Require the original run to complete with the recovered payload bytes
   and the expected history. Apply the claimed-update refusal separately
   using the existing update argument fixture.

Live and offline qualification for each SDK is tracked in
[#534](https://github.com/durable-workflow/.github/issues/534).

## Avro JSON Value vectors

The [Avro JSON Value vectors](avro-json-value-v1.json) pair each `Value`
branch's binary single-object frame with its
[Avro JSON encoding](https://avro.apache.org/docs/current/specification/#json-encoding).
They are a byte-for-byte copy of Server
[`tests/Fixtures/Codec/avro-json-value-v1.json`](https://github.com/durable-workflow/server/blob/dadc8e016634b5acc52d6dfe80f44b8ab234a5e8/tests/Fixtures/Codec/avro-json-value-v1.json),
SHA-256 `4e92cd40b63e946b6761ea5ca8fc85257ebe92df7af665e1e52f803b1e7e606f`.
Native uses them to convert the `{"codec":"avro-json","value":…}`
envelopes of [Server #1598](https://github.com/durable-workflow/server/issues/1598).

- **Valid cases (26).** Every branch, `long` at the 64-bit bounds and around
  2^53, `double` zero signs and spellings, bytes as code points
  U+0000 to U+00FF, Unicode and escaped strings, and nested maps. Map entries
  are written in UTF-8 key order in the binary frame, whatever their order in
  the JSON text.
- **Invalid cases (40).** Each is refused. `error` is the Server's
  classification. An SDK must refuse every case, but it may classify a
  refusal its own way.

Each first-party SDK that sends or reads Avro JSON vendors the same bytes
and checks both directions: the Avro JSON gives exactly `wire_base64`, and
the frame renders to Avro JSON that gives the same frame back. Every copy is
git blob `a23845724cddf6272b191ca15e2c878d2be419fc`.

| SDK | First release | Vendored copy |
| --- | --- | --- |
| Go | v1.1.0 | [`internal/avrojson/testdata/avro-json-value-v1.json`](https://github.com/durable-workflow/sdk-go/blob/main/internal/avrojson/testdata/avro-json-value-v1.json) |
| PHP | 3.55.0 | [`tests/fixtures/avro-json/avro-json-value-v1.json`](https://github.com/durable-workflow/sdk-php/blob/main/tests/fixtures/avro-json/avro-json-value-v1.json) |
| Python | 2.47.0 | [`tests/fixtures/avro_json/avro-json-value-v1.json`](https://github.com/durable-workflow/sdk-python/blob/main/tests/fixtures/avro_json/avro-json-value-v1.json) |
| Rust | 5.15.0 | [`tests/fixtures/avro-json/avro-json-value-v1.json`](https://github.com/durable-workflow/sdk-rust/blob/main/tests/fixtures/avro-json/avro-json-value-v1.json) |

The shared check in [`tests/test_avro_json_value_fixture.py`](../../tests/test_avro_json_value_fixture.py)
does the same with an independent reader and the Apache Avro binary writer.
It also refuses every invalid case and pins the file's SHA-256, so the copy
cannot drift from the Server's.

### Version 2: map member order

[Server #1794](https://github.com/durable-workflow/server/issues/1794)
changed how Native stores an Avro JSON map: from Native 3.57.0 the binary
frame keeps the JSON object's member order, at every depth, instead of UTF-8
key order. The [version 2 vectors](avro-json-value-v2.json) are a
byte-for-byte copy of Server
[`tests/Fixtures/Codec/avro-json-value-v2.json`](https://github.com/durable-workflow/server/blob/e40083a24c2a14d204fa54ec99d879b805beec06/tests/Fixtures/Codec/avro-json-value-v2.json),
SHA-256 `974c20d169f5c5927df2ef8f7da0d8cb62e35c403a589b6d3329d467e5361626`.

- **Valid cases (28).** Every version 1 case, with the same `id` and a value
  that decodes equal. `nested-map-reversed` now pins the member-order bytes,
  and `map-member-order-kept` and `map-sorted-members` are new.
- **Invalid cases (40).** The same cases as version 1.

The version 1 file is unchanged. Every SDK converts each version 2 case's
Avro JSON to exactly `wire_base64`, member order included, so an Avro JSON
answer gives a worker the stored bytes. The PHP, Python and Go SDKs also
render every frame back to the case's Avro JSON. The Rust SDK's maps are always
sorted, so it keeps `nested-map-reversed` and `map-member-order-kept` binary
and checks that they decode equal. Each SDK still checks version 1, comparing
its `nested-map-reversed` case by decoded value.
Every copy is git blob `4e7c0c9d1fab9c2c6d07568cea09df80b51834fd`.

| SDK | First release | Vendored copy |
| --- | --- | --- |
| Go | v1.3.0 | [`internal/avrojson/testdata/avro-json-value-v2.json`](https://github.com/durable-workflow/sdk-go/blob/main/internal/avrojson/testdata/avro-json-value-v2.json) |
| PHP | 3.56.0 | [`tests/fixtures/avro-json/avro-json-value-v2.json`](https://github.com/durable-workflow/sdk-php/blob/main/tests/fixtures/avro-json/avro-json-value-v2.json) |
| Python | 2.48.0 | [`tests/fixtures/avro_json/avro-json-value-v2.json`](https://github.com/durable-workflow/sdk-python/blob/main/tests/fixtures/avro_json/avro-json-value-v2.json) |
| Rust | 5.16.0 | [`tests/fixtures/avro-json/avro-json-value-v2.json`](https://github.com/durable-workflow/sdk-rust/blob/main/tests/fixtures/avro-json/avro-json-value-v2.json) |

The shared check reads the version 2 file with the same independent reader,
keeping member order, and writes it with the Apache Avro binary writer. It
also checks that every version 1 case is present and decodes equal.

## Avro Value framing

The [framing vectors](avro-value-framing-v1.json) pin one rule: a binary
payload frame holds exactly one Value datum. A decoder reads the 10-byte
header and one datum, and the frame must end there. It refuses leftover bytes,
and a datum cut short, with `invalid_payload_framing`. It never returns the
part it could read. [Their schema](avro-value-framing-v1.schema.json) defines
the file.

- **Valid cases (5).** A string, long, bytes, map and array, each with its
  Avro JSON encoding. They are controls for the invalid cases built from them.
- **Invalid cases (12).** `cause` is `trailing_bytes` when a complete datum is
  followed by `trailing_bytes` more bytes, `truncated` when the datum needs
  more bytes than the frame has, and `base64_text` when the bytes are a valid
  frame but the text isn't canonical padded base64 without whitespace. `short-string-length-prefix` is the frame
  that [#818](https://github.com/durable-workflow/.github/pull/818) removed
  from the parallel-group fixtures: the string `late-child` with a length
  prefix of 8. A reader that ignores leftover bytes returns `late-chi` without
  an error. A second datum or a second whole frame after the first datum is
  refused the same way. The three `base64_text` cases spell the valid
  `late-child` frame with a padding bit set, with a trailing line feed, and
  without padding
  ([#824](https://github.com/durable-workflow/.github/issues/824)).

The rule and its reasons are in the
[codec contract](https://github.com/durable-workflow/workflow/blob/main/docs/architecture/polyglot-codec-roundtrip.md#frame-boundaries).
The [codec differential check](../codec-differential/README.md) runs every
case through the Go, PHP, Python, Rust and TypeScript SDKs on each change to
the shared fixtures, and the
[`trailing_bytes` golden vector](https://github.com/durable-workflow/workflow/blob/main/resources/protocol/avro-value-v1-golden.json)
that each SDK vendors covers the same rule in its own tests.
