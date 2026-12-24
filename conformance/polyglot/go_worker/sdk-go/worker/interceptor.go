package worker

import (
	"context"
	"errors"
	"fmt"
)

// Interceptor wraps a worker's workflow tasks and activity attempts, for
// example to add tracing spans (see the otel module's NewTracingInterceptor)
// or application metrics. Register interceptors in Config.Interceptors. The
// first one is outermost: it runs first before the SDK's own handling and
// last after it.
//
// Embed InterceptorBase to implement only the hooks you need.
type Interceptor interface {
	// ExecuteWorkflowTask wraps one workflow task: the replay of committed
	// history plus the new workflow code it runs. Call next exactly once.
	//
	// An interceptor can't change what the workflow records. next returns
	// nil when the task produced its commands, including a workflow that
	// returned an error (a fail_workflow command), and the task failure
	// otherwise. If next fails, the worker reports that failure whatever
	// the interceptor returns. If the interceptor returns an error after
	// next succeeded, or returns without calling next, the worker fails the
	// workflow task instead: nothing is recorded and the Server retries it.
	ExecuteWorkflowTask(ctx context.Context, info WorkflowTaskInfo, next func() error) error

	// ExecuteActivity wraps one activity attempt: decoding its arguments and
	// running the registered callback. Call next exactly once, with ctx or a
	// context derived from it, so the attempt keeps its deadline, heartbeat
	// and cancellation. next returns the callback's error. A non-nil error
	// from the interceptor fails the attempt with that error, even after
	// next succeeded. Returning nil keeps next's outcome: an interceptor
	// can't turn a failed attempt into a completed one, and can't change a
	// completed attempt's result.
	ExecuteActivity(ctx context.Context, info ActivityAttemptInfo, next func(context.Context) error) error
}

// InterceptorBase passes every hook straight through. Embed it in an
// Interceptor that implements only some hooks.
type InterceptorBase struct{}

// ExecuteWorkflowTask runs next.
func (InterceptorBase) ExecuteWorkflowTask(_ context.Context, _ WorkflowTaskInfo, next func() error) error {
	return next()
}

// ExecuteActivity runs next with ctx.
func (InterceptorBase) ExecuteActivity(ctx context.Context, _ ActivityAttemptInfo, next func(context.Context) error) error {
	return next(ctx)
}

// WorkflowTaskInfo identifies one workflow task. It holds identifiers only:
// no arguments, results or headers.
type WorkflowTaskInfo struct {
	Namespace    string
	TaskQueue    string
	WorkerID     string
	TaskID       string
	RunID        string
	WorkflowType string
	// Attempt starts at one.
	Attempt int
	// TraceParent is the run's W3C trace parent when the Server supplied
	// one for this claim, otherwise empty.
	TraceParent string
}

// ActivityAttemptInfo identifies one activity attempt. It holds identifiers
// only: no arguments, results or headers.
type ActivityAttemptInfo struct {
	ActivityInfo
	Namespace    string
	TaskQueue    string
	ActivityType string
	WorkflowType string
	// TraceParent is the scheduling run's W3C trace parent when the Server
	// supplied one for this claim, otherwise empty.
	TraceParent string
}

// ErrInterceptorSkippedNext reports an interceptor that returned without
// calling next.
var ErrInterceptorSkippedNext = errors.New("worker interceptor returned without calling next")

// interceptedWorkflowTask runs core through the interceptor chain. It
// returns core's own error when core failed, and otherwise the chain's
// error. An interceptor panic is an error, not a crash.
func interceptedWorkflowTask(ctx context.Context, chain []Interceptor, info WorkflowTaskInfo, core func() error) error {
	if len(chain) == 0 {
		return core()
	}
	ran := false
	var coreErr error
	run := func() error {
		if ran {
			return errors.New("worker interceptor called next more than once")
		}
		ran = true
		coreErr = core()
		return coreErr
	}
	chainErr := callWorkflowInterceptor(ctx, chain, info, run)
	switch {
	case coreErr != nil:
		return coreErr
	case !ran:
		return errors.Join(ErrInterceptorSkippedNext, chainErr)
	case chainErr != nil:
		return fmt.Errorf("worker interceptor failed the workflow task: %w", chainErr)
	}
	return nil
}

func callWorkflowInterceptor(ctx context.Context, chain []Interceptor, info WorkflowTaskInfo, next func() error) (err error) {
	if len(chain) == 0 {
		return next()
	}
	defer func() {
		if value := recover(); value != nil {
			err = fmt.Errorf("worker interceptor panicked: %v", value)
		}
	}()
	return chain[0].ExecuteWorkflowTask(ctx, info, func() error {
		return callWorkflowInterceptor(ctx, chain[1:], info, next)
	})
}

// interceptedActivity runs core through the interceptor chain. The chain's
// result is the attempt's outcome. A panic propagates to the caller, which
// reports it as the attempt's failure.
func interceptedActivity(ctx context.Context, chain []Interceptor, info ActivityAttemptInfo, core func(context.Context) error) error {
	if len(chain) == 0 {
		return core(ctx)
	}
	ran := false
	var nextErr error
	err := chain[0].ExecuteActivity(ctx, info, func(next context.Context) error {
		if ran {
			return errors.New("worker interceptor called next more than once")
		}
		ran = true
		if next == nil {
			next = ctx
		}
		nextErr = interceptedActivity(next, chain[1:], info, core)
		return nextErr
	})
	switch {
	case !ran:
		return errors.Join(ErrInterceptorSkippedNext, err)
	case err != nil:
		return err
	}
	return nextErr
}
