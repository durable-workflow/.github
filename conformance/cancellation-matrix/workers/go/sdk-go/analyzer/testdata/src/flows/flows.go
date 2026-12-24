package flows

import (
	"context"
	"crypto/rand"
	"maps"
	"net/http"
	"os"
	"runtime"
	"slices"
	"time"

	durable "go.durable-workflow.com/sdk/workflow"
)

type Context = durable.Context

func workflow(ctx Context, input map[string]string, mailbox chan int) error {
	_ = ctx.Now()
	_, _ = currentTime()
	time.Sleep(time.Second)                                             // want "time.Sleep uses wall-clock time"
	_ = os.Getenv("QUEUE")                                              // want "pass configuration as workflow input"
	_ = rand.Reader                                                     // want "capture randomness with workflow.SideEffect"
	_, _ = http.Get("")                                                 // want "move HTTP I/O into an activity"
	_, cancel := context.WithTimeout(context.Background(), time.Second) // want "wall-clock context deadlines"
	defer cancel()

	for range input { // want "map iteration order can change"
	}
	for range maps.Keys(input) { // want "map iteration order can change"
	}
	for range slices.Sorted(maps.Keys(input)) {
	}
	go func() {}()      // want "Go goroutines can change workflow execution order"
	mailbox <- 2        // want "channel communication can block workflow replay"
	_ = <-mailbox       // want "channel communication can block workflow replay"
	for range mailbox { // want "ranging over a channel can block workflow replay"
	}
	select { // want "Go select can change workflow execution order"
	default:
	}

	_, _ = durable.SideEffect(ctx, currentTime)
	var future *durable.Future[int]
	_, _ = future.Get(ctx)
	_, _ = durable.All(ctx, future)
	_, _ = durable.RandomInt64(ctx)
	_, _ = durable.RandomUUID(ctx)
	_, _ = durable.SideEffect(ctx, func() (time.Time, error) {
		for range input {
		}
		for range maps.Keys(input) {
		}
		_ = rand.Reader
		_, _ = rand.Read(make([]byte, 8))
		_ = os.Getenv("QUEUE")
		_ = durable.Sleep(ctx, time.Second) // want "durable workflow operations are unavailable in a SideEffect callback"
		_, _ = durable.RandomInt64(ctx)     // want "durable workflow operations are unavailable in a SideEffect callback"
		_, _ = future.Get(ctx)              // want "durable workflow operations are unavailable in a SideEffect callback"
		_, _ = durable.Select(ctx, future)  // want "durable workflow operations are unavailable in a SideEffect callback"
		_ = os.WriteFile("", nil, 0)        // want "move filesystem and process I/O into an activity"
		return time.Now(), nil
	})
	_, _ = durable.SideEffect(effectArguments(ctx))

	_, _ = durable.AwaitCondition(ctx, durable.ConditionOptions{}, func() bool {
		_ = durable.Sleep(ctx, time.Second)                                                       // want "durable workflow operations are unavailable in read-only handlers"
		_, _ = durable.RandomUUID(ctx)                                                            // want "durable workflow operations are unavailable in read-only handlers"
		_, _ = durable.All(ctx, future)                                                           // want "durable workflow operations are unavailable in read-only handlers"
		_, _ = durable.Select(ctx, future, durable.PrepareTimer(time.Second))                     // want "durable workflow operations are unavailable in read-only handlers"
		_, _ = durable.Parallel(ctx, func(Context) (int, error) { return 0, nil })                // want "durable workflow operations are unavailable in read-only handlers"
		_, _ = durable.CallChildWorkflowWithOptions(ctx, "child", durable.ChildWorkflowOptions{}) // want "durable workflow operations are unavailable in read-only handlers"
		return time.Now().IsZero()                                                                // want "time.Now reads the wall clock"
	})
	return durable.Sleep(ctx, time.Second)
}

func currentTime() (time.Time, error) {
	return time.Now(), nil // want "time.Now reads the wall clock"
}

func effectArguments(ctx durable.Context) (durable.Context, func() (time.Time, error)) {
	return ctx, currentTime
}

func readOnly(_ durable.ReadOnlyContext) time.Time {
	return time.Now() // want "time.Now reads the wall clock"
}

func activity(_ context.Context) time.Time {
	return time.Now()
}

func handlerLiteral() func(durable.Context) time.Time {
	return func(durable.Context) time.Time {
		return time.Now() // want "time.Now reads the wall clock"
	}
}

func stopWorkflow(_ durable.Context, stopProcess bool) {
	if stopProcess {
		os.Exit(1) // want "os.Exit terminates the worker process"
	}

	runtime.Goexit() // want "runtime.Goexit terminates the workflow goroutine"
}

func dropsSteps(ctx Context) error {
	durable.Sleep(ctx, time.Second)                                                    // want "nothing reads the error of this step"
	durable.CallChildWorkflowWithOptions(ctx, "child", durable.ChildWorkflowOptions{}) // want "nothing reads the error of this step"
	(durable.PrepareTimer(time.Second))                                                // want "a prepared step doesn't run by itself"
	durable.PrepareSignal[int]("approve")                                              // want "a prepared step doesn't run by itself"
	durable.PrepareTimer(time.Second).Get(ctx)                                         // want "nothing reads the error of this step"
	_ = durable.Sleep(ctx, time.Second)
	_ = durable.PrepareTimer(time.Second)
	ctx.Now()
	helperWithError()
	timer := durable.PrepareTimer(time.Second)
	_, err := durable.Select(ctx, timer)
	return err
}

func helperWithError() error { return nil }
