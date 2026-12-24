package worker

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"slices"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
)

// ErrWorkerShutdown is the cancellation cause delivered to activity handlers
// when their worker stops.
var ErrWorkerShutdown = errors.New("worker shutdown")

var errActivitySlotRetired = errors.New("shutdown retired an activity slot with a running callback")

// errRegistrationUnknown is a poll that the Server refuses because it doesn't
// know the worker: it has started with another database, or it has deleted the
// registration of a computer that slept for a day.
var errRegistrationUnknown = errors.New("the Server doesn't know this worker")

// errRegistrationSuperseded is a heartbeat that the Server refuses because it
// heard nothing from the worker for too long and gave one of its workflow tasks
// to another worker. The registration gets no more tasks.
var errRegistrationSuperseded = errors.New("the Server gave a task of this worker to another one")

// registrationSuperseded reports whether the Server refused a request because
// it has given up the worker's registration.
func registrationSuperseded(err error) bool {
	var request *transport.Error
	return errors.As(err, &request) && request.Code == "worker_registration_superseded"
}

// WorkerIDInUseError says that another process has registered this worker's ID.
// The Server gives the tasks to that process then, so Run stops with it.
type WorkerIDInUseError struct {
	// WorkerID is the ID that both processes use.
	WorkerID string
}

func (err *WorkerIDInUseError) Error() string {
	return fmt.Sprintf("another process has registered the worker ID %q, so this worker stops: give each worker process a WorkerID of its own", err.WorkerID)
}

// workerIDInUse is why the worker stopped, if another process took its ID.
func workerIDInUse(ctx context.Context) error {
	var inUse *WorkerIDInUseError
	if errors.As(context.Cause(ctx), &inUse) {
		return inUse
	}
	return nil
}

// registrationUnknown reports whether the Server refused a request because it
// doesn't know the worker.
func registrationUnknown(err error) bool {
	var request *transport.Error
	return errors.As(err, &request) && request.Code == "worker_not_registered"
}

const (
	registerAgainMemory    = 3 * time.Minute
	registerAgainMax       = time.Minute
	defaultShutdownTimeout = 20 * time.Second
	activityStopGrace      = 500 * time.Millisecond
	workerDeregisterBudget = 4 * time.Second
	defaultTaskSlots       = 10
)

// Worker runs Config.MaxConcurrentWorkflowTasks workflow slots and
// Config.MaxConcurrentActivityTasks activity slots, and one slot each for
// queries and update validation.
type Worker struct {
	registry *Registry
	config   Config

	mu       sync.Mutex
	done     chan struct{}
	stop     context.CancelCauseFunc
	started  bool
	stopped  bool
	drainErr error
}

// New constructs a worker. Run takes the registry snapshot and registers it.
func New(registry *Registry, config Config) *Worker {
	return &Worker{registry: registry, config: config, done: make(chan struct{})}
}

// Run serves the queue until stopped or ctx ends. It waits for in-flight
// reporting before deregistering the worker. A worker can be run once.
//
// If the Server no longer knows the worker, for example because it has started
// with an empty database, the worker registers again. It also does so after the
// Server heard nothing from it for too long, for example while the computer
// slept, and gave one of its tasks to another worker. Then its running tasks
// finish first.
//
// If another process registers the same worker ID, Run stops as after Stop and
// returns a *WorkerIDInUseError.
//
// While it stops, it repeats the report of a finished activity until the
// shutdown timeout ends, and for at least 5 seconds. If the Server never takes
// the report, Run and Stop return an error that names the activity. That error
// isn't context.Canceled, even if ctx was cancelled.
func (w *Worker) Run(ctx context.Context) error {
	pollContext, stop, err := w.begin(ctx)
	if err != nil {
		return err
	}
	defer stop(ErrWorkerShutdown)
	var drainError error
	defer func() {
		w.mu.Lock()
		w.drainErr = drainError
		close(w.done)
		w.mu.Unlock()
	}()

	if err := pollContext.Err(); err != nil {
		return ctx.Err()
	}
	shutdownTimeout := w.config.ShutdownTimeout
	if shutdownTimeout == 0 {
		shutdownTimeout = defaultShutdownTimeout
	}
	link := newServerLink(w.config)
	var earlier []*service
	for forgotten := 0; ; forgotten++ {
		registration, err := w.register(pollContext, link)
		if err != nil {
			if len(earlier) > 0 && pollContext.Err() != nil {
				err = ctx.Err()
			}
			stop(ErrWorkerShutdown)
			drainError = finishServices(earlier)
			return errors.Join(err, drainError)
		}
		registration.link = link
		registered := time.Now()
		if len(earlier) == 0 {
			registration.logStarted(pollContext)
		} else {
			// Activities of the lost registration still hold their slots.
			registration.activitySlot = earlier[0].registration.activitySlot
		}
		current := startService(pollContext, stop, registration, shutdownTimeout)
		select {
		case <-current.done:
			stop(ErrWorkerShutdown)
			drainError = w.finish(ctx, current, earlier)
			stopCause := ctx.Err()
			if current.registration.lost.err() != nil {
				stopCause = nil
			}
			return errors.Join(current.failure, stopCause, drainError)
		case <-current.forgotten:
		}
		earlier = append(earlier, current)
		if time.Since(registered) > registerAgainMemory {
			forgotten = 0
		}
		wait := registerAgainDelay(forgotten)
		message := "The Server no longer knows this Go worker; it registers again"
		if registration.superseded.Load() {
			message = "The Server gave a task of this Go worker to another one; it registers again once its running tasks have finished"
		}
		registration.logger.WarnContext(pollContext, message,
			"worker_id", registration.workerID, "task_queue", registration.taskQueue, "in", wait)
		if registration.superseded.Load() {
			// A new registration would hand out its running workflow tasks
			// again, with the local activities in them.
			<-current.done
		}
		select {
		case <-time.After(wait):
		case <-pollContext.Done():
		}
	}
}

// service is one registration that serves the queue.
type service struct {
	registration *Registration
	// forgotten closes when the Server no longer knows the registration, or has
	// superseded it. Its polls end then, and its running tasks go on.
	forgotten chan struct{}
	// done closes when no task runs any more. failure is set by then.
	done    chan struct{}
	failure error
}

func startService(ctx context.Context, stop context.CancelCauseFunc, r *Registration, shutdownTimeout time.Duration) *service {
	started := &service{registration: r, forgotten: make(chan struct{}), done: make(chan struct{})}
	go func() {
		defer close(started.done)
		started.failure = serve(ctx, stop, r, shutdownTimeout, sync.OnceFunc(func() { close(started.forgotten) }))
	}()
	return started
}

// finish waits for the running tasks of the stopping worker and deregisters it.
func (w *Worker) finish(ctx context.Context, current *service, earlier []*service) error {
	drainError := finishServices(append(earlier, current))
	if errors.Is(drainError, errActivitySlotRetired) {
		// The original callback may still have side effects. Leave the
		// claim until lease expiry, which fences any replacement attempt.
		return drainError
	}
	if inUse := (*WorkerIDInUseError)(nil); errors.As(current.failure, &inUse) {
		return drainError // The registration belongs to the other process now.
	}
	closeContext, cancel := context.WithTimeout(context.WithoutCancel(ctx), workerDeregisterBudget)
	defer cancel()
	return errors.Join(drainError, current.registration.Deregister(closeContext))
}

func finishServices(services []*service) error {
	var lost, retired error
	for _, served := range services {
		<-served.done
		lost = errors.Join(lost, served.registration.lost.err())
		if served.registration.activityRetired.Load() {
			retired = errActivitySlotRetired
		}
	}
	return errors.Join(lost, retired)
}

// registerAgainDelay is how long a worker waits before it registers again,
// after the Server has forgotten it so many times in a row: nothing at first,
// then 1 s and twice as long each time, up to a minute.
func registerAgainDelay(forgotten int) time.Duration {
	if forgotten == 0 {
		return 0
	}
	return min(time.Second<<min(forgotten-1, 6), registerAgainMax)
}

// register repeats a registration that got no answer or a transient refusal
// until ctx ends, so a worker can start before its Server.
func (w *Worker) register(ctx context.Context, link *serverLink) (*Registration, error) {
	delay := firstReportRetryDelay
	for {
		registration, err := w.registerOnce(ctx)
		if err == nil || !transientReportFailure(err) {
			link.answered(ctx)
			return registration, err
		}
		if ctx.Err() != nil {
			return nil, errors.Join(err, context.Cause(ctx))
		}
		link.failed(ctx, "Go worker can't register yet; it tries again until the Server answers", err)
		select {
		case <-time.After(delay):
		case <-ctx.Done():
			return nil, errors.Join(err, context.Cause(ctx))
		}
		delay = min(2*delay, maxReportRetryDelay)
	}
}

func (w *Worker) registerOnce(ctx context.Context) (*Registration, error) {
	// Receive the incarnation fence even if Stop races with registration.
	request, stop := reportContext(ctx, time.Now().Add(reportRequestBudget))
	defer stop()
	return Register(request, w.registry, w.config)
}

func (r *Registration) logStarted(ctx context.Context) {
	if r.logger == nil {
		return
	}
	r.logger.InfoContext(ctx, "Go worker started and waits for tasks", "worker_id", r.workerID, "task_queue", r.taskQueue,
		"server", r.http.Endpoint(), "namespace", r.http.Namespace(),
		"workflows", slices.Sorted(maps.Keys(r.workflows)), "activities", slices.Sorted(maps.Keys(r.activities)))
}

func (w *Worker) begin(ctx context.Context) (context.Context, context.CancelCauseFunc, error) {
	if w == nil {
		return nil, nil, errors.New("worker requires a registry")
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.registry == nil || w.done == nil {
		return nil, nil, errors.New("worker requires a registry")
	}
	if w.started || w.stopped {
		return nil, nil, errors.New("worker has already been started or stopped")
	}
	if w.config.ShutdownTimeout < 0 {
		return nil, nil, errors.New("worker shutdown timeout cannot be negative")
	}
	pollContext, stop := context.WithCancelCause(ctx)
	w.stop = stop
	w.started = true
	return pollContext, stop, nil
}

// Stop stops new polls and waits for in-flight reports and deregistration.
// The worker's configured shutdown timeout governs callback cancellation.
// A later Stop may continue waiting after an earlier caller's deadline.
func (w *Worker) Stop(ctx context.Context) error {
	if w == nil {
		return errors.New("worker requires a registry")
	}
	w.mu.Lock()
	if !w.started {
		w.stopped = true
		w.mu.Unlock()
		return nil
	}
	w.stop(ErrWorkerShutdown)
	done := w.done
	w.mu.Unlock()

	select {
	case <-done:
		w.mu.Lock()
		defer w.mu.Unlock()
		return w.drainErr
	case <-ctx.Done():
		return ctx.Err()
	}
}

// serve runs until ctx ends or a poll fails for good. If the Server no longer
// knows the registration, or has superseded it, serve calls forgotten, stops
// only its polls, and returns when the running tasks have ended.
func serve(ctx context.Context, stop context.CancelCauseFunc, r *Registration, shutdownTimeout time.Duration, forgotten func()) error {
	polls, stopPolls := context.WithCancelCause(ctx)
	defer stopPolls(ErrWorkerShutdown)
	r.followToken(stop)
	r.stopping = ctx
	taskContext, cancelTasks := context.WithCancelCause(context.WithoutCancel(ctx))
	defer cancelTasks(ErrWorkerShutdown)
	finished := make(chan struct{})
	drainDone := make(chan struct{})
	abandonActivity := make(chan struct{})
	stopDrain := context.AfterFunc(ctx, func() {
		defer close(drainDone)
		advanceWorkerDrain(finished, shutdownTimeout, cancelTasks, abandonActivity)
	})
	defer func() {
		close(finished)
		if !stopDrain() {
			<-drainDone
		}
	}()

	if r.heartbeatEvery > 0 {
		heartbeatCtx, cancelHeartbeat := context.WithCancel(polls)
		heartbeatDone := make(chan struct{})
		go func() {
			defer close(heartbeatDone)
			switch err := r.runWorkerHeartbeats(heartbeatCtx); {
			case errors.Is(err, errRegistrationSuperseded):
				r.superseded.Store(true)
				forgotten()
				stopPolls(err)
			case err != nil:
				// As at any stop, running activities may finish: the Server
				// still takes their results, but none of a workflow task.
				stop(err)
			}
		}()
		defer func() {
			cancelHeartbeat()
			<-heartbeatDone
		}()
	}

	if r.sessions != nil {
		renewalCtx, cancelRenewals := context.WithCancel(taskContext)
		renewalsDone := make(chan struct{})
		go func() {
			defer close(renewalsDone)
			r.runWorkerSessionRenewals(renewalCtx)
		}()
		defer func() {
			cancelRenewals()
			<-renewalsDone
		}()
	}

	results := make(chan error, cap(r.workflowSlot)+cap(r.activitySlot)+2)
	pollers := r.startPollers(polls, taskContext, abandonActivity, results)
	if pollers == 0 {
		return errors.New("worker has no workflow or activity handlers")
	}

	var failure error
	for range pollers {
		err := <-results
		if errors.Is(err, errRegistrationUnknown) {
			stopPolls(err)
			forgotten()
		} else if err != nil {
			failure = errors.Join(failure, err)
			stop(err)
		}
	}
	if refused := refusedTokenCause(ctx); refused != nil {
		return refused
	}
	if inUse := workerIDInUse(ctx); inUse != nil {
		return inUse
	}
	if failure == nil && ctx.Err() == nil && polls.Err() == nil {
		return errors.New("worker has no remaining task slots")
	}
	return failure
}

// startPollers starts one poller per workflow and activity slot and one each
// for queries and update validation, and returns how many it started.
func (r *Registration) startPollers(ctx, taskContext context.Context, abandonActivity <-chan struct{}, results chan<- error) int {
	started := 0
	start := func(slots int, runOne func(context.Context, context.Context, *claimedTask) (bool, error)) {
		gate := &tokenGate{}
		for range slots {
			go func() { results <- r.poll(ctx, taskContext, gate, runOne) }()
		}
		started += slots
	}
	if len(r.workflows) > 0 {
		start(cap(r.workflowSlot), r.runOneWorkflow)
	}
	if len(r.activities) > 0 {
		runActivity := func(pollContext, taskContext context.Context, task *claimedTask) (bool, error) {
			return r.runOneActivity(pollContext, taskContext, abandonActivity, task)
		}
		start(cap(r.activitySlot), runActivity)
	}
	if len(r.queries) > 0 {
		start(1, r.runOneQuery)
	}
	if r.protectedSignals || r.protectedUpdates || len(r.validators) > 0 {
		start(1, r.runOneUpdateValidation)
	}
	return started
}

func advanceWorkerDrain(finished <-chan struct{}, grace time.Duration, cancelTasks context.CancelCauseFunc, abandonActivity chan<- struct{}) {
	timer := time.NewTimer(grace)
	defer timer.Stop()
	select {
	case <-finished:
		return
	case <-timer.C:
		cancelTasks(ErrWorkerShutdown)
	}
	timer.Reset(activityStopGrace)
	select {
	case <-finished:
	case <-timer.C:
		close(abandonActivity)
	}
}

func (r *Registration) poll(pollContext, taskContext context.Context, gate *tokenGate, runOne func(context.Context, context.Context, *claimedTask) (bool, error)) error {
	failures := 0
	for pollContext.Err() == nil {
		var task claimedTask
		worked, err := gate.poll(pollContext, r.ridesOutRefusal, func() (bool, error) {
			return runOne(pollContext, taskContext, &task)
		})
		if task.retired {
			// This slot's callback may still be running. The other slots continue.
			return nil
		}
		if err == nil {
			failures = 0
			r.link.answered(pollContext)
			if !worked && r.pollTimeoutSeconds() == 0 {
				waitBeforeNextPoll(pollContext)
			}
			continue
		}
		if pollContext.Err() != nil {
			r.lost.add(task.activity, err)
			if worked && errors.Is(context.Cause(pollContext), errRegistrationUnknown) && !registrationUnknown(err) {
				r.logger.WarnContext(pollContext, "The Server took no result of a task from before it lost this Go worker",
					append(append([]any{"worker_id", r.workerID}, task.attrs()...), failureAttrs(err)...)...)
			}
			return nil
		}
		if errors.Is(err, errWorkflowSlotRetired) || errors.Is(err, errQuerySlotRetired) || errors.Is(err, errUpdateValidationSlotRetired) {
			return nil
		}
		if registrationUnknown(err) {
			// A task of this registration is lost. The run waits, and the Server
			// sends the task again.
			r.link.answered(pollContext)
			return fmt.Errorf("%w: %w", errRegistrationUnknown, err)
		}
		if worked {
			attrs := append([]any{"worker_id", r.workerID}, task.attrs()...)
			if task.ended {
				r.logger.WarnContext(pollContext, "Go workflow ended with an error", append(attrs, failureAttrs(err)...)...)
				continue
			}
			level := slog.LevelWarn
			if task.workflow != nil {
				// The run makes no progress until a task succeeds.
				level = slog.LevelError
				attrs = append(attrs, "what_happens_now", "the run waits and the Server sends the task again")
			}
			r.logger.Log(pollContext, level, "Go worker task failed", append(attrs, failureAttrs(err)...)...)
			continue
		}
		if r.ridesOutRefusal(err) {
			continue
		}
		var request *transport.Error
		if !errors.As(err, &request) {
			return err
		}
		if serverLost(err) {
			r.link.failed(pollContext, "Go worker lost the Server; it tries again until the Server answers", err)
		} else if request.StatusCode != 0 && request.StatusCode != http.StatusTooManyRequests {
			return err
		}
		failures++
		waitBeforeRetry(pollContext, failures, err)
	}
	return nil
}

func waitBeforeNextPoll(ctx context.Context) {
	select {
	case <-time.After(250 * time.Millisecond):
	case <-ctx.Done():
	}
}
