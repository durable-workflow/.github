# Replay and codec regression corpora

Confirmed replay and payload-codec defects must add the smallest durable,
language-neutral reproducer before their fixes complete. A test that rebuilds
the same inputs from implementation details is useful coverage, but is not
regression-corpus evidence.

Each participating repository declares guarded implementation paths and
checked-in fixture locations in `regression-corpus-policy.json`. The validator:

- inventories individual semantic cases rather than test methods;
- rejects duplicate identities;
- prevents existing evidence from being changed or moved, and codec evidence
  from being removed;
- requires each case added with a change to guarded code to fail without that
  change and to pass with it, so a copy of an older case is refused; and
- names the guarded files when they change without a new case.

A fix brings a case that failed before. A cleanup of the same code can't bring
one, so its pull request explains why recorded runs and payloads still behave
the same. The recorded cases run in the normal test suite either way.

A running workflow survives the step from the previous release to the next, and
nothing older is carried forward. So a recorded replay case may be removed,
whole, when the release that recorded it is older than the previous release. It
may never be changed. The pull request names that release. Codec cases stay,
because the wire format doesn't age.

A new fixture may name an older fixture in `supersedes`; the old one stays
until it is retired by the rule above. `protocol_version` always
names the worker protocol (or codec version) the evidence was recorded under;
never raise it to label a fixture. A superseding fixture either declares a
different protocol version or keeps the same one and declares a higher
`fixture_revision` (an integer, 1 when absent). A fixture with a wrong
`protocol_version` isn't corrected in place: a new one supersedes it.

## Fixture choice

Replay fixes should use an existing official golden-history bundle format when
the runtime already consumes it. Otherwise add one
`durable-workflow.replay-regression/v1` history or command-sequence fixture per
defect.

Codec fixes add the same `durable-workflow.codec-regression/v1` wire fixture to
every applicable official binding. The fixture records the tagged value, Avro
schema version and fingerprint, exact framing, stable accept/reject policy, and
the bindings to which it applies. The supported binding identifiers are
`go`, `php`, `python`, and `rust`.

In a participating implementation repository, run its normal focused runtime
test and:

```bash
python scripts/ci/validate-regression-corpus.py \
  --base-ref <target-branch-or-commit>
```

The policy and evidence schemas are machine-owned. Contributor prose is not
tested for exact wording.

## Server Transport And Resource Changes

Server's broad payload-path classifier identifies code that needs review; it
cannot determine whether a change fixes a wire-format defect. Request-body
limits, streaming storage, reference retention, and metadata-only reads need
HTTP, integrity, resource-limit, and recovery tests. Do not add an unrelated wire
fixture merely to satisfy a count, or claim that rewriting source around a tiny
fixture proves a large-request memory bound.

When no wire fixture is added, Server reports the affected paths for maintainer
review without requiring corpus growth or per-file source-instrumented proof.
The PR must explain why existing wire semantics remain intact and link the
defect-specific regression: reproduce the original failure, exercise the actual
changed surface, and verify resource limits and recovery where relevant. Review
this before merging; a green inventory check alone does not prove the fix.

Confirmed wire-format, type-identity, framing, or codec acceptance defects still
require the smallest applicable portable fixture. Existing codec fixtures remain
immutable and execute in the normal suite. New Server wire fixtures retain the
counterfactual checks below. This distinction does not relax product tests or
authorize skipping a failing reproduction.

PHP Server codec regressions use a single counterfactual proof for one defect. Its
`boundaries` list names each changed pre-existing public boundary, and the
Server validator executes and attributes that proof independently for every
listed source path. Newly added guarded abstractions have candidate-focused
coverage instead because they do not have a real base implementation to
revert. The proof document is defined by
`server-codec-counterfactual-schema.json`.

The Native Server proof manifest selects the portable fixture and each changed, pre-existing Rust boundary
responsible for the defect. The repository's official adapter submits the
fixture's wire bytes through the supported API and records the fixture identity
and wire digest. Qualification checks the exact candidate, the target revision,
and the candidate with each claimed boundary restored separately. The candidate
must satisfy the contract. The target revision and every boundary reversion must
reach the assertion and fail it. Existing PHP proof manifests remain immutable
evidence for their historical revisions. [Native proof schema](native-server-codec-counterfactual-schema.json)
