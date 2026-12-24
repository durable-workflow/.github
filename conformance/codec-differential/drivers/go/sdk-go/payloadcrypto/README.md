# Optional Go payload keyring

`go.durable-workflow.com/sdk/payloadcrypto` supplies an XChaCha20-Poly1305
keyring for the core SDK's `payload.Codec`. The keyring uses
`golang.org/x/crypto/chacha20poly1305` and gives each seal operation a random
24-byte nonce. The core module has no third-party dependency.

Provide 32-byte keys from your application's secret storage and give each key
a unique, stable ID. To rotate, build a new keyring with the old read keys and
select a new writer ID. An empty writer ID creates a read-only keyring.
The namespace and logical operation passed to `payload.Codec` must match the
destination that owns the original payload.

For offline replay, use a read-only keyring with the keys that were active
when the history was written. Supply the exact namespace spelling from your
deployment configuration and provide any stored objects referenced by the
export.

```go
keyring, err := payloadcrypto.NewKeyring("", historyKeys)
if err != nil {
    return err
}
return worker.ReplayExportWithOptions(ctx, registry, history, worker.ReplayOptions{
    PayloadCodec:     payload.Codec{Protector: keyring},
    PayloadNamespace: "payments",
    ExternalPayloads: storedObjects,
})
```

`worker.ReplayDirectoryWithOptions` and `worker.ReplayContinuationWithOptions`
accept the same options. For histories that mix ordinary and protected frames during a
migration, set `AllowPlainRead` on the payload codec.

To protect live payloads, set `PayloadCodec` on both `client.Config` and
`worker.Config` with the namespace spelling registered on the
Server. Use a keyring with an active writer and retain the read keys needed by
existing runs. Before you turn protection on for a queue with open runs, set
`AllowPlainRead`, or they stop at their first recorded payload. A zero codec
keeps ordinary Avro.

Prepare keyed signals with `client.PrepareSignal` and protected updates with
`client.PrepareUpdate`. Save the preparation before submitting so you can
retry the same request with its original ciphertext. Use `Offload` before the
first submission when the namespace has external payload storage and you want
to retain a reference.

A workflow with protection can't run local activities, signal other workflows,
call Nexus operations or use workflow and message streams. The run ends at such
a call, and the error names the step. The workflow can't handle that error, so
compensation for its earlier steps doesn't run. The reason that a workflow gives
to `CancellationScope.Cancel` isn't sent, and the worker logs that once. The reason of a client's `Handle.Cancel` isn't
encrypted, because operators see it in Waterline and `dw`.

The details of an error stay in the worker, which logs that once: a failed
activity or workflow is reported with its type and message only. A heartbeat is
sent without its details too, so a later attempt finds none. Workflow and command identifiers, search fields, memo, labels,
heartbeat messages and error text remain metadata. Strict FIPS-only mode refuses XChaCha20-Poly1305
when the keyring is constructed.
