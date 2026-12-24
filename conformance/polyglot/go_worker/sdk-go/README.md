# Durable Workflow Go SDK

[![CI](https://github.com/durable-workflow/sdk-go/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/durable-workflow/sdk-go/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Write long-running processes as ordinary Go code that survives crashes, restarts
and deployments, with [Durable Workflow](https://durable-workflow.com/).

## Run your first workflow

You need Docker, and Go 1.26 or later. Start a Server on your machine:

```sh
docker rm -f durable-workflow-server >/dev/null 2>&1 || true
docker run -d --pull always --name durable-workflow-server \
  -p 127.0.0.1:8080:8080 \
  -v durable-workflow-quickstart:/app/database \
  -e DW_AUTH_TOKEN=dev-token \
  -e DW_WATERLINE_ENABLED=true \
  durableworkflow/server:3 &&
until curl -sf http://localhost:8080/api/ready >/dev/null; do sleep 1; done &&
echo "The Server is ready."
```

Create a project:

```sh
mkdir hello-workflow && cd hello-workflow
go mod init hello-workflow
go get go.durable-workflow.com/sdk@latest
```

Save this program as `main.go`. It is a worker, which runs your workflow and its
activity, and a client, which starts a run and waits for the result.

```go
package main

import (
	"cmp"
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"log"
	"os"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/client"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

type person struct{ Name string }

var (
	hello = dw.Workflow[person, string]("hello.workflow")
	greet = dw.Activity[person, string]("hello.greet")
)

// An activity does the work that can fail: it calls APIs, databases and so on.
func greetActivity(_ context.Context, in person) (string, error) {
	return "Hello, " + in.Name + "!", nil
}

// A workflow calls activities. The Server records every result, so a restarted
// worker goes on where the workflow was.
func helloWorkflow(ctx workflow.Context, in person) (string, error) {
	return workflow.CallActivity(ctx, greet, in)
}

func main() {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	server := cmp.Or(os.Getenv("DURABLE_WORKFLOW_SERVER_URL"), "http://localhost:8080")
	token := cmp.Or(os.Getenv("DURABLE_WORKFLOW_AUTH_TOKEN"), "dev-token")

	var registry worker.Registry
	c, err := client.New(client.Config{Endpoint: server, Token: token})
	if err := errors.Join(err,
		worker.RegisterWorkflow(&registry, hello, helloWorkflow),
		worker.RegisterActivity(&registry, greet, greetActivity)); err != nil {
		log.Fatal(err)
	}
	w := worker.New(&registry, worker.Config{Endpoint: server, Token: token, TaskQueue: "hello", WorkerID: "hello-" + rand.Text()})
	go func() {
		if err := w.Run(ctx); err != nil && ctx.Err() == nil {
			log.Fatal(err)
		}
	}()

	run, err := client.Start(ctx, c, hello, client.StartOptions{WorkflowID: "hello-" + rand.Text(), TaskQueue: "hello"}, person{Name: "Durable Workflow"})
	if err != nil {
		log.Fatal(err)
	}
	result, err := run.Result(ctx)
	if err != nil {
		log.Fatal(err)
	}
	if err := w.Stop(ctx); err != nil {
		log.Fatal(err)
	}
	fmt.Println(result)
}
```

Run it:

```sh
go run .
```

The worker logs that it started, and the last line is the result:

```text
Hello, Durable Workflow!
```

Open <http://localhost:8080/waterline> and enter `dev-token` to see the run and its history.
This removes the Server and its data:
`docker rm -f durable-workflow-server && docker volume rm durable-workflow-quickstart`.

**Next:** [write your second workflow](https://durable-workflow.com/docs/second-workflow),
which retries a failing activity and waits for a signal.

## A worker that runs for good

A worker in a process of its own runs until SIGTERM, which `docker stop`, systemd
and Kubernetes send, or Ctrl+C. It then takes no new tasks and finishes the
running ones, for up to 20 seconds.

```go
ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
defer stop()
if err := w.Run(ctx); err != nil && !errors.Is(err, context.Canceled) {
	log.Fatal(err)
}
```

## Learn more

- [Go guide](https://durable-workflow.com/docs/polyglot/go/): signals, updates, timers, child workflows, retries, versioning, replay tests
- [API reference](https://go.durable-workflow.com/)
- [Server for production](https://durable-workflow.com/docs/polyglot/server/), with your own database and tokens
- [`examples/fullworkflow`](examples/fullworkflow/README.md): a timer, a query, an update and a signal in one workflow
- [Changelog](CHANGELOG.md), [contributing](CONTRIBUTING.md) and [security](SECURITY.md)

The SDK is available under the [MIT License](LICENSE).
