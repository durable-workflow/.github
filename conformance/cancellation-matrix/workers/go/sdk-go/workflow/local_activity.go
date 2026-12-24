package workflow

import (
	"errors"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// DefaultLocalActivityStartToCloseTimeout bounds each attempt of a local
// activity that sets no start-to-close, schedule-to-close or heartbeat
// timeout. It matches the Server's default for a remote activity.
const DefaultLocalActivityStartToCloseTimeout = time.Hour

// maxLocalActivityAttempts is the Server's limit on the attempts one local
// activity reports.
const maxLocalActivityAttempts = 100

// LocalActivityOptions controls one local activity call. Nonzero timeouts
// must be positive whole seconds. A local activity runs in the workflow
// worker, so it has no task queue or schedule-to-start timeout.
type LocalActivityOptions struct {
	// StartToCloseTimeout limits a single attempt. With no timeout set, an
	// attempt gets DefaultLocalActivityStartToCloseTimeout.
	StartToCloseTimeout time.Duration
	// ScheduleToCloseTimeout limits the activity across all attempts and
	// their backoff.
	ScheduleToCloseTimeout time.Duration
	// HeartbeatTimeout limits the time between heartbeats during an attempt.
	HeartbeatTimeout time.Duration
	// RetryPolicy allows at most 100 attempts. Nil runs one attempt.
	RetryPolicy *ActivityRetryPolicy
	// CancellationPolicy applies when a cancellation scope other than the
	// root is cancelled while the local activity runs in it:
	// ActivityCancellationTryCancel, the default, or
	// ActivityCancellationWaitForStop. The Server must list the policy in
	// prepared_local_activity_cancellation_policies. A local activity
	// can't use ActivityCancellationAbandon, or a policy inside Parallel.
	// Outside a scope the policy has no effect: a run cancellation ends
	// the workflow task that runs the activity.
	CancellationPolicy ActivityCancellationPolicy
}

// CallLocalActivity runs a registered activity in this workflow worker and
// waits for its result, without an activity task. The worker must set
// worker.Config.LocalActivities. Input must be a struct.
//
// The worker runs every attempt inline in the workflow task, renewing the
// task's lease, and records the outcome with the task. Replay returns the
// recorded outcome without calling the activity again. A worker lost before
// the Server records the outcome runs the activity again, so it must be
// idempotent. Keep attempts short: the workflow task holds its lease, and
// other work for the run waits, until the activity finishes. Use
// CallActivity for long work.
//
// A terminal failure or timeout returns a *durableworkflow.ActivityError,
// as CallActivity does.
//
// Inside a cancellation scope other than the root, or inside a Parallel
// branch, a local activity takes Native's prepared path. The Server then admits each attempt
// before its callback runs and records each outcome as it happens: a
// retry ends the workflow task, and the next task runs the next attempt
// after its backoff. A worker lost during an attempt leaves it to the next
// task, which records it as interrupted and retries it if attempts remain.
// The Server enforces the timeouts. A failure keeps its type, message and
// retry decision, but not ApplicationError.Details. Cancelling the scope
// stops the callback by cancelling its context, under the call's
// CancellationPolicy. Local activities can't run in a selection.
func CallLocalActivity[In, Out any](ctx Context, ref durableworkflow.ActivityRef[In, Out], input In) (Out, error) {
	defer workflowcontext.Pause(ctx.state())()
	return callLocalActivity(ctx, ref, input, LocalActivityOptions{}, workflowcontext.Caller())
}

// CallLocalActivityWithOptions runs a local activity with per-call
// deadlines and retries. See CallLocalActivity.
func CallLocalActivityWithOptions[In, Out any](ctx Context, ref durableworkflow.ActivityRef[In, Out], input In, options LocalActivityOptions) (Out, error) {
	defer workflowcontext.Pause(ctx.state())()
	return callLocalActivity(ctx, ref, input, options, workflowcontext.Caller())
}

func callLocalActivity[In, Out any](ctx Context, ref durableworkflow.ActivityRef[In, Out], input In, options LocalActivityOptions, source workflowcontext.Source) (Out, error) {
	var out Out
	prepared, err := options.prepare()
	if err != nil {
		return out, err
	}
	name, blob, err := activityArguments(ref, input)
	if err != nil {
		return out, err
	}
	err = workflowcontext.CallLocalActivity(ctx.state(), name, blob, prepared, &out, source)
	return out, err
}

func (options LocalActivityOptions) prepare() (workflowcontext.ActivityOptions, error) {
	switch options.CancellationPolicy {
	case "", ActivityCancellationTryCancel, ActivityCancellationWaitForStop:
	default:
		return workflowcontext.ActivityOptions{}, errors.New("a local activity's cancellation policy must be try_cancel or wait_cancellation_completed")
	}
	prepared, err := ActivityOptions{
		StartToCloseTimeout:    options.StartToCloseTimeout,
		ScheduleToCloseTimeout: options.ScheduleToCloseTimeout,
		HeartbeatTimeout:       options.HeartbeatTimeout,
		RetryPolicy:            options.RetryPolicy,
		CancellationPolicy:     options.CancellationPolicy,
	}.prepare()
	if err != nil {
		return workflowcontext.ActivityOptions{}, err
	}
	if policy := prepared.RetryPolicy; policy != nil {
		if policy.MaxAttempts > maxLocalActivityAttempts {
			return workflowcontext.ActivityOptions{}, errors.New("local activities support at most 100 attempts")
		}
		policy.MaxAttempts = max(1, policy.MaxAttempts)
	}
	if prepared.StartToClose == 0 && prepared.ScheduleToClose == 0 && prepared.Heartbeat == 0 {
		prepared.StartToClose = int64(DefaultLocalActivityStartToCloseTimeout / time.Second)
	}
	return prepared, nil
}
