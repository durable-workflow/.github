# What `patched` decides

[`patched-cases.json`](patched-cases.json) holds ten cases of `patched` and
`deprecate_patch` that have the same outcome in every SDK. Each SDK keeps a copy
and runs it in its own tests, without a Server. The Go SDK once answered false for
every new run, and no test showed that it differed from the others.

Every case has four parts:

- `history` is what the worker gets with the workflow task. Sequence numbers count
  from 1.
- `workflow` lists the workflow's steps. The timer right after a `patched` step
  belongs to the new code, and it runs only when that step returned true.
- `decisions` are the results of the `patched` calls in one execution of the
  workflow's code.
- `commands` is what the worker then sends. Compare the fields that the case lists
  and ignore any others. Compare the number of commands too.

The worker declares no staged patches. An ID in the worker's list of supported
patches waits until the Server activates it, which these cases don't cover.

Change the file here first, then copy it to the SDKs:

| SDK | Copy |
| --- | --- |
| Go | `worker/testdata/shared/patched-cases.json` |
| PHP | |
| Python | `tests/fixtures/shared/patched-cases.json` |
| Rust | `tests/fixtures/patched-cases.json` |
| TypeScript | `test/workflow/fixtures/shared/patched-cases.json` |
