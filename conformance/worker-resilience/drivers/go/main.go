// The Go worker for the worker resilience check. See ../../README.md for what
// each driver has to do.
package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

type plan struct {
	Mode             string `json:"mode"`
	Seconds          int    `json:"seconds"`
	Heartbeat        bool   `json:"heartbeat"`
	StartToClose     int    `json:"start_to_close"`
	HeartbeatTimeout int    `json:"heartbeat_timeout"`
}

var (
	runPlan = dw.Workflow[plan, string]("resilience.run")
	work    = dw.Activity[plan, string]("resilience.work")
)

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
	}
	return "done", nil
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
	var registry worker.Registry
	if err := errors.Join(
		worker.RegisterWorkflow(&registry, runPlan, run),
		worker.RegisterActivity(&registry, work, doWork),
	); err != nil {
		panic(err)
	}
	// Zero is the SDK's default, for each of these.
	poll, _ := strconv.Atoi(os.Getenv("POLL_SECONDS"))
	limit, _ := strconv.Atoi(os.Getenv("REFUSED_LIMIT_SECONDS"))
	shutdown, _ := strconv.Atoi(os.Getenv("SHUTDOWN_SECONDS"))
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM)
	defer stop()
	err := worker.New(&registry, worker.Config{
		Endpoint: os.Getenv("SERVER_URL"), Token: os.Getenv("TOKEN"), Namespace: "default",
		TaskQueue: os.Getenv("TASK_QUEUE"), WorkerID: os.Getenv("WORKER_ID"), LocalActivities: true,
		PollTimeout: seconds(poll), RefusedTokenTimeout: seconds(limit),
		ShutdownTimeout: seconds(shutdown),
	}).Run(ctx)
	if ctx.Err() == nil || (err != nil && !errors.Is(err, context.Canceled)) {
		fmt.Println("worker ended:", err)
		os.Exit(1)
	}
}
