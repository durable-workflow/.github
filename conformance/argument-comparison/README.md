# When a step's arguments have changed

Replay compares the arguments that the workflow's code passes to a step with the
ones in history. [`cases-v1.json`](cases-v1.json) says when they count as changed,
so that all SDKs give the same answer. It applies to activities, local activities
and signals to other workflows.

## Rules

- **Meaning counts, not bytes.** Compare the decoded values.
- **Maps:** the order of the keys doesn't matter. A key with null is the same as a
  missing key.
- **Numbers:** an integer and a float are the same when their exact values are, such
  as `2` and `2.0`. Don't convert an integer to a float to compare it:
  `9007199254740993` isn't `9007199254740992.0`.
- **Lists and the argument list itself:** order, length and nulls count.
- **Everything else** is the same only with the same type and value. `2` isn't
  `"2"`, `true` isn't `1`, and an empty string, list or map isn't null.
- **An argument that can't be read** is reported as not compared, not as changed.
  That happens when the key of an encrypted payload is missing, or when an
  externally stored payload isn't supplied. The cases don't cover this, because it
  depends on the SDK's API.

## Cases

- `recorded_blob` and `current_blob` are the two argument lists in the Avro codec.
  A test decodes and compares these.
- `recorded` and `current` show the same values as JSON, for people. Bytes are
  written as `{"bytes": "<hex>"}`.
- `differences` lists the paths that differ: list positions in order, map keys in
  the order of their UTF-8 bytes. `[0].order.items[1].price` is the price of the
  second item in the first argument. A key that isn't a plain name is quoted, as in
  `[0]["first name"]`. The empty list means that nothing has changed.

Swapping the two sides gives the same paths.

[`compare.py`](compare.py) is a reference for the rules. `python3 -m unittest
tests.test_argument_comparison` checks the cases against it.

Change the file here first, then copy it to the SDKs.
