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

## Activity result decode recovery

The [activity result recovery fixture](activity-result-decode-recovery-v1.json)
uses a valid recorded Avro map and two workflow workers with different result
bindings. [Its schema](activity-result-decode-recovery-v1.schema.json) describes
the expected fault and recovery.

1. Start the workflow and let its activity return the named Avro golden value.
   Claim the next workflow task with a worker whose activity return binding
   expects a long. The callback may catch or ignore the conversion error.
2. Verify the worker reports a fenced workflow-task failure with the event,
   history sequence, and codec error named in `expected.fault`. Check that the
   selected run is still waiting and has no terminal outcome.
3. Have a compatible replacement worker process the re-delivered task and
   finish the timer. Read the completed result for the same run ID and compare
   its recovered map to the named Avro golden frame. Count activity invocations
   and compare the canonical history with `expected.recovery.history`.

The first consumer is the [Go Native 3.33.2 control](https://github.com/durable-workflow/sdk-go/pull/22).
Installed SDK coverage and the other payload boundaries are tracked in
[#534](https://github.com/durable-workflow/.github/issues/534).
