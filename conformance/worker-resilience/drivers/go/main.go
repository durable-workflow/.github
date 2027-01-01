// The Go worker for the worker resilience check. See ../../README.md for what
// each driver has to do.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/client"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

type plan struct {
	Mode             string `json:"mode"`
	Seconds          int    `json:"seconds"`
	Heartbeat        bool   `json:"heartbeat"`
	StartToClose     int    `json:"start_to_close"`
	HeartbeatTimeout int    `json:"heartbeat_timeout"`
	Signals          int    `json:"signals"`
}

var (
	runPlan    = dw.Workflow[plan, string]("resilience.run")
	work       = dw.Activity[plan, string]("resilience.work")
	echo       = dw.Activity[list, list]("resilience.echo")
	reserve    = dw.Activity[plan, string]("resilience.reserve")
	signalGo   = dw.Signal[signalInput]("go")
	signalHalt = dw.Signal[signalInput]("halt")
	queryState = dw.Query[dw.Unit, string]("state")
	updateAdd  = dw.Update[signalInput, int]("add")

	count    = dw.Workflow[plan, string]("resilience.count")
	received = dw.Query[dw.Unit, int]("received")
	check    = dw.Update[expected, int]("check")
)

// expected is how many "go" signals the caller of "check" has sent.
type expected struct {
	Received int `json:"received"`
}

type (
	addedKey    struct{}
	haltedKey   struct{}
	receivedKey struct{}
)

type list struct {
	Items []string `json:"items"`
}

type signalInput struct {
	Reason string `json:"reason"`
}

func seconds(value int) time.Duration { return time.Duration(value) * time.Second }

func run(ctx workflow.Context, p plan) (string, error) {
	switch p.Mode {
	case "activity":
		return workflow.CallActivityWithOptions(ctx, work, p, workflow.ActivityOptions{
			StartToCloseTimeout: seconds(p.StartToClose), HeartbeatTimeout: seconds(p.HeartbeatTimeout),
		})
	case "local":
		return workflow.CallLocalActivity(ctx, work, p)
	case "cleanup":
		err := workflow.Sleep(ctx, time.Hour)
		var cancelled *workflow.CancellationError
		if errors.As(err, &cancelled) {
			if _, cleanupErr := workflow.CallActivity(ctx, work, p); cleanupErr != nil {
				return "", cleanupErr
			}
		}
		return "", err
	case "signal-wait":
		if _, err := workflow.CallActivity(ctx, work, p); err != nil {
			return "", err
		}
		if _, err := workflow.AwaitSignal(ctx, signalGo); err != nil {
			return "", err
		}
		return workflow.CallActivity(ctx, work, p)
	case "signal-race", "signal-race-first", "signal-race-twice":
		halted := new(bool)
		ctx = workflow.WithValue(ctx, haltedKey{}, halted)
		if p.Mode != "signal-race-first" {
			if _, err := workflow.CallActivity(ctx, work, p); err != nil {
				return "", err
			}
		}
		races := 1
		if p.Mode == "signal-race-twice" {
			races = 2
		}
		for range races {
			condition, err := workflow.PrepareCondition(workflow.ConditionOptions{Key: "halted", Revision: "v1"},
				func() bool { return *halted })
			if err != nil {
				return "", err
			}
			if _, err := workflow.Select(ctx, workflow.PrepareTimer(time.Minute), condition); err != nil {
				return "", err
			}
		}
		return workflow.CallActivity(ctx, work, p)
	case "signal-false-in-race":
		halted := new(bool)
		ctx = workflow.WithValue(ctx, haltedKey{}, halted)
		condition, err := workflow.PrepareCondition(workflow.ConditionOptions{
			Key: "halted", Revision: "v1", Timeout: seconds(p.StartToClose),
		}, func() bool { return *halted })
		if err != nil {
			return "", err
		}
		if _, err := workflow.Select(ctx, workflow.PrepareTimer(seconds(p.Seconds)), condition); err != nil {
			return "", err
		}
	case "update-condition-in-race":
		added := new(bool)
		ctx = workflow.WithValue(ctx, addedKey{}, added)
		condition, err := workflow.PrepareCondition(workflow.ConditionOptions{Key: "added", Revision: "v1"},
			func() bool { return *added })
		if err != nil {
			return "", err
		}
		if _, err := workflow.Select(ctx, workflow.PrepareTimer(time.Minute), condition); err != nil {
			return "", err
		}
	case "changed-side-effect", "changed-argument":
		return changedValue(ctx, p.Mode)
	case "failure-before-step":
		charge, err := workflow.PrepareActivity(work, p)
		if err != nil {
			return "", err
		}
		if _, err := workflow.CallActivity(ctx, reserve, p); err != nil {
			return "", err
		}
		if _, err := workflow.All(ctx, charge); err != nil {
			return "", err
		}
	case "signal-count":
		received := new(int)
		ctx = workflow.WithValue(ctx, receivedKey{}, received)
		never, err := workflow.PrepareCondition(workflow.ConditionOptions{Key: "never", Revision: "v1"},
			func() bool { return false })
		if err != nil {
			return "", err
		}
		if _, err := workflow.Select(ctx, workflow.PrepareTimer(time.Second), never); err != nil {
			return "", err
		}
		for range 10 {
			if _, err := workflow.CallActivity(ctx, work, p); err != nil {
				return "", err
			}
		}
		if _, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "all", Revision: "v1"},
			func() bool { return *received >= p.Signals }); err != nil {
			return "", err
		}
	}
	return "done", nil
}

// registerCount registers a workflow that counts its signals. Once all are
// there, it starts a timer that shows in history how many it has seen.
func registerCount(registry *worker.Registry) error {
	seen := func(ctx interface{ Value(any) any }) int {
		counted, _ := ctx.Value(receivedKey{}).(*int)
		return *counted
	}
	return errors.Join(
		worker.RegisterWorkflow(registry, count, func(ctx workflow.Context, input plan) (string, error) {
			ctx = workflow.WithValue(ctx, receivedKey{}, new(int))
			if _, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "all", Revision: "v1"},
				func() bool { return seen(ctx) >= input.Signals }); err != nil {
				return "", err
			}
			return "done", workflow.Sleep(ctx, time.Duration(1000+seen(ctx))*time.Second)
		}),
		worker.RegisterSignal(registry, count, signalGo, func(ctx workflow.Context, _ signalInput) error {
			*ctx.Value(receivedKey{}).(*int)++
			return nil
		}),
		worker.RegisterQuery(registry, count, received, func(ctx workflow.ReadOnlyContext, _ dw.Unit) (int, error) {
			return seen(ctx), nil
		}),
		worker.RegisterUpdate(registry, count, check, func(ctx workflow.Context, _ expected) (int, error) {
			return seen(ctx), nil
		}),
		worker.RegisterUpdateValidator(registry, count, check, func(ctx workflow.ReadOnlyContext, sent expected) error {
			if seen(ctx) != sent.Received {
				return fmt.Errorf("the validator sees %d signals", seen(ctx))
			}
			return nil
		}),
	)
}

// changedValue changes a list after a side effect returned it, or after an activity got it.
func changedValue(ctx workflow.Context, mode string) (string, error) {
	items, expected := []string{"book"}, "book"
	if mode == "changed-side-effect" {
		var err error
		if items, err = workflow.SideEffect(ctx, func() ([]string, error) { return []string{"book"}, nil }); err != nil {
			return "", err
		}
		items[0], expected = items[0]+" and pen", "book and pen"
	} else {
		echoed, err := workflow.PrepareActivity(echo, list{Items: items})
		if err != nil {
			return "", err
		}
		items[0] = "pen"
		answers, err := workflow.All(ctx, echoed)
		if err != nil {
			return "", err
		}
		items = answers[0].Items
	}
	if err := workflow.Sleep(ctx, 5*time.Second); err != nil {
		return "", err
	}
	if items[0] != expected {
		return "", fmt.Errorf("the list holds %v", items)
	}
	return "done", nil
}

// readHistory prints the sequence of each event that the client reads.
func readHistory() error {
	c, err := client.New(client.Config{Endpoint: os.Getenv("SERVER_URL"), Token: os.Getenv("TOKEN"), Namespace: "default"})
	if err != nil {
		return err
	}
	selected, err := client.SelectRun[string](c, os.Getenv("WORKFLOW_ID"), os.Getenv("RUN_ID"))
	if err != nil {
		return err
	}
	sequences := []int64{}
	for event, err := range selected.HistoryEvents(context.Background(), client.HistoryOptions{}) {
		if err != nil {
			return err
		}
		sequences = append(sequences, event.Sequence)
	}
	line, err := json.Marshal(sequences)
	fmt.Println("history", string(line))
	return err
}

func doWork(ctx context.Context, p plan) (string, error) {
	fmt.Println("activity starts")
	if p.Heartbeat {
		if err := worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{Message: "working"}); err != nil {
			return "", err
		}
	}
	select {
	case <-time.After(seconds(p.Seconds)):
	case <-ctx.Done():
		fmt.Println("activity stopped:", context.Cause(ctx))
		return "", ctx.Err()
	}
	fmt.Println("activity ends")
	return "done", nil
}

func main() {
	if os.Getenv("ROLE") == "history" {
		if err := readHistory(); err != nil {
			panic(err)
		}
		return
	}
	var registry worker.Registry
	if err := errors.Join(
		worker.RegisterWorkflow(&registry, runPlan, run),
		registerCount(&registry),
		worker.RegisterActivity(&registry, work, doWork),
		worker.RegisterActivity(&registry, echo, func(_ context.Context, items list) (list, error) { return items, nil }),
		worker.RegisterActivity(&registry, reserve, func(context.Context, plan) (string, error) {
			return "", &dw.ApplicationError{Type: "SoldOut", Message: "sold out", NonRetryable: true}
		}),
		worker.RegisterQuery(&registry, runPlan, queryState, func(workflow.ReadOnlyContext, dw.Unit) (string, error) { return "done", nil }),
		worker.RegisterSignal(&registry, runPlan, signalGo, func(ctx workflow.Context, _ signalInput) error {
			if received, ok := ctx.Value(receivedKey{}).(*int); ok {
				*received++
			}
			return nil
		}),
		worker.RegisterSignal(&registry, runPlan, signalHalt, func(ctx workflow.Context, _ signalInput) error {
			// Only the race has the value.
			if halted, ok := ctx.Value(haltedKey{}).(*bool); ok {
				*halted = true
			}
			return nil
		}),
	); err != nil {
		panic(err)
	}
	// Go refuses a race with a condition in every workflow that has an update handler.
	if os.Getenv("MODE") == "update-condition-in-race" {
		if err := worker.RegisterUpdate(&registry, runPlan, updateAdd, func(ctx workflow.Context, _ signalInput) (int, error) {
			if added, ok := ctx.Value(addedKey{}).(*bool); ok {
				*added = true
			}
			return 1, nil
		}); err != nil {
			panic(err)
		}
	}
	// Zero is the SDK's default, for each of these.
	poll, _ := strconv.Atoi(os.Getenv("POLL_SECONDS"))
	limit, _ := strconv.Atoi(os.Getenv("REFUSED_LIMIT_SECONDS"))
	shutdown, _ := strconv.Atoi(os.Getenv("SHUTDOWN_SECONDS"))
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM)
	defer stop()
	err := worker.New(&registry, worker.Config{
		Endpoint: os.Getenv("SERVER_URL"), Token: os.Getenv("TOKEN"), Namespace: "default",
		TaskQueue: os.Getenv("TASK_QUEUE"), WorkerID: os.Getenv("WORKER_ID"),
		PollTimeout: seconds(poll), RefusedTokenTimeout: seconds(limit),
		ShutdownTimeout: seconds(shutdown), StickyExecution: os.Getenv("KEEP_RUNS") != "",
	}).Run(ctx)
	if ctx.Err() == nil || (err != nil && !errors.Is(err, context.Canceled)) {
		fmt.Println("worker ended:", err)
		os.Exit(1)
	}
}
