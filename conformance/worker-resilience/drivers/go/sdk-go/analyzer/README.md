# Go workflow vet analyzer

Install `workflowcheck`, then run it from the module that contains your
workflows. Choose packages with SDK workflow or handler code.

```sh
go install go.durable-workflow.com/sdk/analyzer/cmd/workflowcheck@latest
go vet -vettool="$(go env GOPATH)/bin/workflowcheck" ./workflows/...
```

The analyzer finds functions and literals whose first parameter is an SDK
`workflow.Context` or `workflow.ReadOnlyContext`. It follows directly resolved
calls within the package and checks their wall-clock and random inputs, map
iteration, native concurrency, and common filesystem, HTTP, and database I/O.
It reports a step whose error nothing reads, and a prepared step that nothing
awaits, because it never runs. Assign the results to `_` if that is on purpose.
It checks command use in read-only handlers, condition predicates, and
`SideEffect` callbacks. An analyzed package with no workflow functions produces
a diagnostic so a package selection mistake is visible in CI.

Run it on workflow packages alongside the usual Go vet and replay tests. The
checks cover statically resolved code in that package. Dynamic dispatch and
imported helper bodies need design review and replay tests.
