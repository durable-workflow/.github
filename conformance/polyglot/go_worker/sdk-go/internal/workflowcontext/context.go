// Package workflowcontext holds the context state supplied by the workflow engine.
package workflowcontext

import (
	"errors"
	"log/slog"
	"reflect"
	"runtime"
	"time"

	"go.durable-workflow.com/sdk/avro"
)

type value struct {
	key, data any
	parent    *value
}

// ReadOnlyContext contains the clock, values and run identity of its source
// context.
type ReadOnlyContext struct {
	now      time.Time
	clock    func() time.Time
	values   *value
	identity Identity
}

// Identity names the workflow instance and the run that an execution belongs
// to, as the Server's task for that run reports them.
type Identity struct {
	WorkflowID string
	RunID      string
}

// WithIdentity records the executing run's identity on a context.
func WithIdentity(ctx Context, identity Identity) Context {
	ctx.view.identity = identity
	return ctx
}

// ViewWithIdentity records the executing run's identity on a view.
func ViewWithIdentity(view ReadOnlyContext, identity Identity) ReadOnlyContext {
	view.identity = identity
	return view
}

// Identity returns the executing run's identity, or zero values outside one.
func (ctx Context) Identity() Identity {
	return ctx.view.identity
}

// Identity returns the observed run's identity, or zero values outside one.
func (ctx ReadOnlyContext) Identity() Identity {
	return ctx.identity
}

// Context is the writable context assigned to an executing workflow or handler.
type Context struct {
	logger   *slog.Logger
	view     ReadOnlyContext
	sleep    func(time.Duration, Source) error
	activity func(string, string, ActivityOptions, any, Source) error
	// localActivity runs a registered activity inline and records it.
	localActivity func(string, string, ActivityOptions, any, Source) error
	stream        func(StreamDirective, Source) error
	child         func(string, string, ChildWorkflowOptions, any, Source) error
	continuation  func(string, Source) error
	// continueWith closes the run with successor options.
	continueWith func(string, ContinuationOptions, Source) error
	sideEffect   func(func() (avro.Value, error), any, Source) error
	awaitSignal  func(string, any, Source) error
	condition    func(Condition, func() bool, ReadOnlyContext, Source) (bool, error)
	patch        func(string, Source) (bool, error)
	version      func(string, Source) (int, error)
	// getVersion records or replays a ranged version marker.
	getVersion func(string, int, int, Source) (int, error)
	parallel   func(Context, []func(Context) error, Source) error
	// parallelPolicy is the failure policy of the group that Parallel
	// starts with this context, or empty for the default.
	parallelPolicy string
	selection      selectionRuntime
	// externalSignal sends a signal_external_workflow command.
	externalSignal func(ExternalSignal, Source) (ExternalSignalOutcome, error)
	// serviceOperation sends a start_service_operation command.
	serviceOperation func(ServiceOperation, any, Source) (ServiceOperationOutcome, error)
	// metadata sends an upsert_memo or upsert_search_attributes command.
	metadata func(MetadataUpsert, Source) error
	// messages receives a batch of an inbound message stream.
	messages func(string, int, func(*avro.Value) error, Source) ([]Message, error)
	// historyBudget records or replays a history budget reading.
	historyBudget func(Source) (HistoryBudget, error)
	offline       bool
	pause         func() func()
	atOperation   func(ReadOnlyContext)
	interrupted   func() bool
	scopes        *ScopeRuntime
}

var silentLogger = slog.New(slog.DiscardHandler)

// WithLogger supplies the replay-aware logger for an executing callback.
func WithLogger(ctx Context, logger *slog.Logger) Context {
	ctx.logger = logger
	return ctx
}

// Logger returns the worker's logger with workflow and task identity.
// It suppresses records while history is being replayed or when no live
// workflow callback is running. A derived logger shares this behavior.
func (ctx Context) Logger() *slog.Logger {
	if ctx.logger == nil {
		return silentLogger
	}
	return ctx.logger
}

// ObserveOperations gives the dispatcher the context of each durable operation.
func ObserveOperations(ctx Context, observe func(ReadOnlyContext)) Context {
	ctx.atOperation = observe
	return ctx
}

// HandlerContext gives a synchronous handler its workflow's observations.
func HandlerContext(view ReadOnlyContext) Context {
	return Context{view: view}
}

func (ctx Context) observe() {
	if ctx.atOperation != nil {
		ctx.atOperation(ctx.view)
	}
	ctx.enterScope()
}

// Source identifies the workflow call that authored a durable command.
type Source struct {
	File string
	Line int
}

// Caller returns the call site above the public workflow operation.
func Caller() Source {
	_, file, line, _ := runtime.Caller(2)
	return Source{File: file, Line: line}
}

// New constructs a context at the workflow's replayed time.
func New(now time.Time) Context {
	return Context{view: ReadOnlyContext{now: now}}
}

// WithRuntime provides the observations and yield point owned by a replay.
func WithRuntime(clock func() time.Time, sleep func(time.Duration, Source) error, activity func(string, string, ActivityOptions, any, Source) error, continuation func(string, Source) error, sideEffect func(func() (avro.Value, error), any, Source) error, awaitSignal func(string, any, Source) error, pause func() func()) Context {
	return Context{
		view: ReadOnlyContext{clock: clock}, sleep: sleep, activity: activity,
		continuation: continuation, sideEffect: sideEffect, awaitSignal: awaitSignal, pause: pause,
	}
}

// WithInterruption reports when the replay has suspended at a task boundary
// or faulted, so helpers stop calling workflow code that cannot run.
func WithInterruption(ctx Context, interrupted func() bool) Context {
	ctx.interrupted = interrupted
	return ctx
}

// Interrupted reports whether the replay can no longer run workflow
// operations in this attempt. Every later operation returns the same error.
func Interrupted(ctx Context) bool {
	return ctx.interrupted != nil && ctx.interrupted()
}

// Pause pauses workflow diagnostics while an SDK operation runs.
func Pause(ctx Context) func() {
	if ctx.pause == nil {
		return func() {}
	}
	return ctx.pause()
}

// CallActivity dispatches a prepared Avro argument list and decodes the result.
func CallActivity(ctx Context, name, arguments string, options ActivityOptions, destination any, source Source) error {
	if ctx.activity == nil {
		return errors.New("workflow activities require an executing workflow")
	}
	ctx.observe()
	return ctx.activity(name, arguments, options, destination, source)
}

// WithLocalActivityRuntime provides the replay-owned local activity call.
func WithLocalActivityRuntime(ctx Context, call func(string, string, ActivityOptions, any, Source) error) Context {
	ctx.localActivity = call
	return ctx
}

// CallLocalActivity runs or replays a local activity and decodes its result.
func CallLocalActivity(ctx Context, name, arguments string, options ActivityOptions, destination any, source Source) error {
	if ctx.localActivity == nil {
		return errors.New("local activities require an executing workflow")
	}
	ctx.observe()
	return ctx.localActivity(name, arguments, options, destination, source)
}

// WithOfflineReplay marks the context of a workflow replaying an export.
func WithOfflineReplay(ctx Context, offline bool) Context {
	ctx.offline = offline
	return ctx
}

// ReplayActivity matches a prepared positional argument list during offline replay.
func ReplayActivity(ctx Context, name, arguments string, destination any, source Source) error {
	if !ctx.offline {
		return errors.New("positional activity replay requires an offline workflow context")
	}
	return CallActivity(ctx, name, arguments, ActivityOptions{}, destination, source)
}

// ChildWorkflowOptions contains the durable policies authored with a child.
type ChildWorkflowOptions struct {
	CancellationPolicy string
	ParentClosePolicy  string
	// WorkflowID is the requested child ID; empty lets the Server assign one.
	WorkflowID string
	// TaskQueue is the child's queue; empty uses the parent's.
	TaskQueue   string
	RetryPolicy *ActivityRetryPolicy
	// ExecutionTimeoutSeconds, RunTimeoutSeconds and TimeoutCleanupSeconds
	// are zero when unset.
	ExecutionTimeoutSeconds int64
	RunTimeoutSeconds       int64
	TimeoutCleanupSeconds   int64
}

// WithChildRuntime provides the replay-owned child workflow call.
func WithChildRuntime(ctx Context, call func(string, string, ChildWorkflowOptions, any, Source) error) Context {
	ctx.child = call
	return ctx
}

// CallChildWorkflow dispatches a prepared child workflow argument list.
func CallChildWorkflow(ctx Context, name, arguments string, options ChildWorkflowOptions, destination any, source Source) error {
	if ctx.child == nil {
		return errors.New("child workflows require an executing workflow")
	}
	ctx.observe()
	return ctx.child(name, arguments, options, destination, source)
}

// ReplayChildWorkflow supplies the recorded call's positional arguments.
func ReplayChildWorkflow(ctx Context, name, arguments string, destination any, source Source) error {
	if !ctx.offline {
		return errors.New("positional child replay requires an offline workflow context")
	}
	return CallChildWorkflow(ctx, name, arguments, ChildWorkflowOptions{}, destination, source)
}

// ContinuationOptions are the successor fields of a continue_as_new
// command. Empty fields are not sent.
type ContinuationOptions struct {
	WorkflowType string
	Queue        string
	TargetBuild  string
}

// WithContinuationRuntime binds continue-as-new with successor options.
func WithContinuationRuntime(ctx Context, continuation func(string, ContinuationOptions, Source) error) Context {
	ctx.continueWith = continuation
	return ctx
}

// ContinueAsNew closes the executing run with prepared successor arguments.
func ContinueAsNew(ctx Context, arguments string, options ContinuationOptions, source Source) error {
	if options != (ContinuationOptions{}) {
		if ctx.continueWith == nil {
			return errors.New("continue-as-new options require an executing workflow")
		}
		ctx.observe()
		return ctx.continueWith(arguments, options, source)
	}
	if ctx.continuation == nil {
		return errors.New("continue-as-new requires an executing workflow")
	}
	ctx.observe()
	return ctx.continuation(arguments, source)
}

// SideEffect reads or records the result of a synchronous observation.
func SideEffect(ctx Context, callback func() (avro.Value, error), destination any, source Source) error {
	if ctx.sideEffect == nil {
		return errors.New("side effects require an executing workflow")
	}
	ctx.observe()
	return ctx.sideEffect(callback, destination, source)
}

// AwaitSignal binds the delivered input for an open workflow signal wait.
func AwaitSignal(ctx Context, name string, destination any, source Source) error {
	if ctx.awaitSignal == nil {
		return errors.New("signal waits require an executing workflow")
	}
	ctx.observe()
	return ctx.awaitSignal(name, destination, source)
}

// Sleep calls the replay-owned yield point.
func Sleep(ctx Context, duration time.Duration, source Source) error {
	if ctx.sleep == nil {
		return errors.New("workflow sleep requires an executing workflow")
	}
	ctx.observe()
	return ctx.sleep(duration, source)
}

// WithValue returns a child context with one additional workflow-scoped value.
func WithValue(ctx Context, key, data any) Context {
	if key == nil || !reflect.ValueOf(key).Comparable() {
		panic("workflow context key must be non-nil and comparable")
	}
	ctx.view.values = &value{key: key, data: data, parent: ctx.view.values}
	return ctx
}

// ReadOnly returns the observation view used by query handlers.
func (ctx Context) ReadOnly() ReadOnlyContext {
	return ctx.view
}

// Snapshot keeps the workflow values and freezes the clock for a query.
func Snapshot(view ReadOnlyContext, now time.Time) ReadOnlyContext {
	return ReadOnlyContext{now: now, values: view.values, identity: view.identity}
}

// Now returns the replayed workflow time.
func (ctx Context) Now() time.Time {
	return ctx.view.Now()
}

// Value looks up a workflow-scoped value.
func (ctx Context) Value(key any) any {
	return ctx.view.Value(key)
}

// Now returns the replayed workflow time.
func (ctx ReadOnlyContext) Now() time.Time {
	if ctx.clock != nil {
		return ctx.clock()
	}
	return ctx.now
}

// Value looks up a workflow-scoped value.
func (ctx ReadOnlyContext) Value(key any) any {
	if key == nil || !reflect.ValueOf(key).Comparable() {
		return nil
	}
	for current := ctx.values; current != nil; current = current.parent {
		if current.key == key {
			return current.data
		}
	}
	return nil
}
