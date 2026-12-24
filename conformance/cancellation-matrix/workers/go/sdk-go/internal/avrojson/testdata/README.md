# Avro JSON Value vectors

Both files are unmodified copies of the Server's shared vectors. Never edit
them here: change the Server fixture first and copy the new bytes into every
official binding. `TestVendoredVectorsArePinned` checks both digests.

## v2

`avro-json-value-v2.json` is an unmodified copy of
`tests/Fixtures/Codec/avro-json-value-v2.json` from
[durable-workflow/server](https://github.com/durable-workflow/server/blob/e40083a24c2a14d204fa54ec99d879b805beec06/tests/Fixtures/Codec/avro-json-value-v2.json),
last changed in server commit `e40083a24c2a14d204fa54ec99d879b805beec06`
(server#1794).

- File SHA-256 `974c20d169f5c5927df2ef8f7da0d8cb62e35c403a589b6d3329d467e5361626`
- 28 valid datums with their exact single-object wire bytes. Map entries are
  in member order: `nested-map-reversed` and `map-member-order-kept` pin
  unsorted bytes.
- 40 refusals with the Server's error names

## v1

`avro-json-value-v1.json` is an unmodified copy of
`tests/Fixtures/Codec/avro-json-value-v1.json` from
[durable-workflow/server](https://github.com/durable-workflow/server/blob/dadc8e016634b5acc52d6dfe80f44b8ab234a5e8/tests/Fixtures/Codec/avro-json-value-v1.json),
last changed in server commit `dadc8e016634b5acc52d6dfe80f44b8ab234a5e8`.

- File SHA-256 `4e92cd40b63e946b6761ea5ca8fc85257ebe92df7af665e1e52f803b1e7e606f`
- 26 valid datums with their exact single-object wire bytes
- 40 refusals with the Server's error names

v1's `nested-map-reversed` pins UTF-8 key order bytes for members sent in
another order. The codec keeps member order, so for that one case the v1 test
compares decoded Values; the v2 file pins its member-order bytes.
