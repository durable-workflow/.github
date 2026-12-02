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
