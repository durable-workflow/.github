package worker

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"path/filepath"
	"runtime/debug"
	"sort"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/worker/internal/failure"
	"go.durable-workflow.com/sdk/worker/interop"
	"go.durable-workflow.com/sdk/workflow"
)

var errWorkflowSuspended = errors.New("workflow suspended at a durable operation")

// ShapeMismatch reports a workflow's divergence from recorded history.
type ShapeMismatch struct {
	Sequence int
	// HistorySequence identifies the record for a command-kind mismatch. Zero
	// means the mismatch has no recorded event position in this diagnostic.
	HistorySequence int
	// Expected describes the command or result authored by the workflow.
	Expected string
	Recorded string
	File     string
	Line     int
	// Reason is a stable code: recorded_command_mismatch,
	// recorded_command_detail_mismatch, recorded_commands_unconsumed,
	// activity_identity_mismatch, or
	// side_effect_result_missing.
	Reason string
	detail string
}

// Error identifies the command and Go call site. Only an offline replay shows
// values: the arguments that differ from the recorded ones.
func (err *ShapeMismatch) Error() string {
	return fmt.Sprintf("shape_mismatch at command %d (%s:%d), expected %s, recorded %s. %s",
		err.Sequence, filepath.Base(err.File), err.Line, err.Expected, err.Recorded, err.detail)
}

// ShapeMismatchReport is a command-kind divergence in the cross-release replay
// conformance format. Recorded and Replayed use worker protocol command names.
//
// Experimental: the format follows the shared conformance corpus and may
// gain or change fields in a v1 minor release.
type ShapeMismatchReport struct {
	Type            string `json:"type"`
	HistorySequence int    `json:"history_sequence"`
	Recorded        string `json:"recorded"`
	Replayed        string `json:"replayed"`
}

// ConformanceReport returns a portable report for a command-kind mismatch
// with a known history position. Both live and offline replay can produce it.
// Other mismatches, such as a change to an existing command's arguments, return false.
//
// Experimental: see ShapeMismatchReport.
func (err *ShapeMismatch) ConformanceReport() (ShapeMismatchReport, bool) {
	if err == nil || err.HistorySequence < 1 || err.Reason != "recorded_command_mismatch" {
		return ShapeMismatchReport{}, false
	}
	recorded, replayed := replayCommandName(err.Recorded), replayCommandName(err.Expected)
	if recorded == "" || replayed == "" || recorded == replayed {
		return ShapeMismatchReport{}, false
	}
	return ShapeMismatchReport{
		Type: "workflow_history_shape_mismatch", HistorySequence: err.HistorySequence,
		Recorded: recorded, Replayed: replayed,
	}, true
}

func replayCommandName(kind string) string {
	switch kind {
	case "activity":
		return "schedule_activity"
	case "timer":
		return "start_timer"
	case "signal":
		return "open_signal_wait"
	case "condition wait":
		return "open_condition_wait"
	case "side effect":
		return "record_side_effect"
	case "continue_as_new":
		return "continue_as_new"
	default:
		return ""
	}
}

func shapeMismatch(sequence int, expected, recorded, reason, detail string, source workflowcontext.Source) *ShapeMismatch {
	return &ShapeMismatch{
		Sequence: sequence, Expected: expected, Recorded: recorded,
		File: source.File, Line: source.Line, Reason: reason, detail: detail,
	}
}

type workflowPanicError struct {
	value any
	stack string
}

func (err *workflowPanicError) Error() string {
	return fmt.Sprintf("workflow handler panicked: %v", err.value)
}

type historyEvent struct {
	ID        string          `json:"id"`
	TaskID    json.RawMessage `json:"workflow_task_id,omitempty"`
	CommandID string          `json:"workflow_command_id,omitempty"`
	Sequence  int             `json:"sequence"`
	Kind      string          `json:"event_type"`
	Recorded  time.Time       `json:"recorded_at"`
	Payload   json.RawMessage `json:"payload"`
}

type workflowCommand struct {
	workflowPatchMarker
	parallelGroup
	*selectionReceipt
	updateCommand
	conditionFields
	localActivityFields
	*serviceOperationFields
	metadataFields
	childTimeouts
	WorkflowStream *workflowStreamDirective `json:"workflow_stream,omitempty"`
	workflowcontext.ActivityTimeouts
	TaskQueue          string                               `json:"queue,omitempty"`
	RetryPolicy        *workflowcontext.ActivityRetryPolicy `json:"retry_policy,omitempty"`
	CancellationPolicy string                               `json:"cancellation_policy,omitempty"`
	WorkerSession      *workflowcontext.WorkerSession       `json:"worker_session,omitempty"`
	ParentClosePolicy  string                               `json:"parent_close_policy,omitempty"`
	Type               string                               `json:"type"`
	Sequence           int                                  `json:"sequence,omitempty"`
	DelaySeconds       int64                                `json:"delay_seconds,omitempty"`
	ActivityType       string                               `json:"activity_type,omitempty"`
	WorkflowType       string                               `json:"workflow_type,omitempty"`
	SignalName         string                               `json:"signal_name,omitempty"`
	Arguments          *avroEnvelope                        `json:"arguments,omitempty"`
	TargetWorkflowID   string                               `json:"workflow_id,omitempty"`
	TargetRunID        string                               `json:"run_id,omitempty"`
	Result             *avroEnvelope                        `json:"result,omitempty"`
	Exception          *failure.Application                 `json:"exception,omitempty"`
	Failure            *interruptedBy                       `json:"failure,omitempty"`
	// FailedStep and FailedActivity name the activity whose failure a
	// fail_workflow command reports, so the Server can redrive the run.
	FailedStep     int    `json:"failed_step_sequence,omitempty"`
	FailedActivity string `json:"failed_activity_execution_id,omitempty"`
	// TargetBuild selects a continue-as-new successor's build.
	TargetBuild string `json:"target_build,omitempty"`
	scopeCommand
	source workflowcontext.Source
}

// interruptedBy says that a failure is only the cancellation of the run.
type interruptedBy struct {
	Interruption string `json:"interruption"`
}

type replayStep struct {
	id                      string
	selection               selectionMember
	selectionHistory        *selectionHistory
	parallelBarrier         parallelBarrierMember
	groupCancelled          bool
	parallelCondition       parallelConditionMember
	delay                   int64
	historySeq              int
	resolved                time.Time
	openedAt                int
	resolvedAt              int
	activity                *activityStep
	child                   *childStep
	sideEffect              *sideEffectStep
	external                *externalSignalStep
	service                 *serviceCallStep
	patch                   *workflowPatchMarker
	numericVersion          bool
	metadata                *metadataStep
	signal                  *signalStep
	condition               *conditionStep
	cancellation            *cancellationReplay
	timerFireAt             time.Time
	cancelledBeforeSchedule bool
	// scope is the cancellation scope an activity, timer or child joined.
	// It is empty at the root.
	scope     string
	scopeStep *scopeStep
	// scopeDelivery is the scope whose cancellation was delivered at this
	// operation, and scopeKind the call kind of an unscheduled boundary.
	scopeDelivery *scopeRecord
	scopeKind     string
	scopeStopped  bool
	// waitStop is the scope whose delivery cancelled this signal or
	// condition wait.
	waitStop *scopeRecord
}

type activityStep struct {
	name              string
	inlineArguments   string
	recordedArguments *avro.Value
	argumentsUnread   bool
	schedule          activitySchedule
	attempt           string
	previousAttempt   string
	result            avro.Value
	resultSequence    int
	failure           *durableworkflow.ActivityError
	stop              *activityStopHistory
	// reused marks a completion a redrive copied without its arguments or
	// options.
	reused bool
	// local marks an activity the workflow worker ran and recorded with its
	// task (execution_mode local).
	local bool
	// started counts the attempts history records as started.
	started int
	// lateOutcome marks a scoped abandon activity whose outcome history
	// records after its scope's delivery.
	lateOutcome bool
}

type replayResult struct {
	command               *workflowCommand
	prefix                []workflowCommand
	err                   error
	workflowReturnedError bool
	// cancelled says that only the cancellation, which the workflow got in a
	// scope, ended it.
	cancelled bool
	// failedActivity is the step whose activity failure the workflow
	// returned, when it returned one.
	failedActivity     *activityFailureBoundary
	cancellationIntent *cancellationBoundary
	scopeIntent        *scopeIntent
	preparedIntent     *preparedIntent
	skipReport         bool
	observation        workflow.ReadOnlyContext
	// messages is what the completion reports about message streams.
	messages messageStreamCompletion
}

type workflowReplay struct {
	taskContext         context.Context
	steps               []replayStep
	historySize         int
	cursor              int
	now                 time.Time
	fault               error
	suspended           bool
	yielded             chan *workflowCommand
	unwind              chan struct{}
	watch               *workflowWatch
	offline             bool
	observing           bool
	undelivered         map[string]bool // signals received and not yet applied
	observedRequest     int             // the pending request for the run's cancellation
	cancelledSteps      int             // steps ended by stepAfterDelivery at cancelledStepsAt
	cancelledStepsAt    int
	payloadLimits       workerPayloadLimits
	reader              replayPayloadReader
	sideEffectBytes     int
	patchDecisions      map[string]bool
	versionDecisions    map[string]int
	computingSideEffect bool
	evaluatingCondition bool
	runningParallel     bool
	nextCondition       uint64
	conditionBindings   []interop.ConditionBinding
	prefix              []workflowCommand
	updateHandlers      map[string]registeredHandler[workflow.Context]
	signalHandlers      map[string]registeredHandler[workflow.Context]
	// messages holds the signals and updates that the workflow hasn't reached
	// yet, and arrived the signals that wait for an AwaitSignal.
	messages []*workflowMessage
	arrived  []*workflowMessage
	// nextStep is the index of the recorded step after the current one, while
	// a handler runs.
	nextStep              int
	handlerCancelledScope bool
	// taskID and taskStarted belong to the claim. A condition that becomes
	// true in it moves the workflow's clock to its start.
	taskID              string
	taskStarted         time.Time
	operationContext    workflow.ReadOnlyContext
	identity            workflowcontext.Identity
	turns               []workflowTaskTurn
	behaviorFlags       *replayBehaviorFlags
	patchStates         map[string]stagedPatchState
	stagedPatchIDs      map[string]struct{}
	logHandler          slog.Handler
	logGate             *workflowLogGate
	cancellation        *cancellationReplay
	cancellationApplied bool
	cancellationIntent  *cancellationBoundary
	cancelSelections    []*selectionHistory

	scopes          *scopeHistory
	runOpen         bool
	scopeIntent     *scopeIntent
	operationScope  string
	handlerRequests map[int]bool
	scheduleOrigin  *workflowcontext.ScheduleOrigin
	// local runs local activities at the frontier. It is nil when the worker
	// did not opt in, and in offline and observing replays.
	local localRunner
	// prepared is the claim's prepared local support, or nil, and
	// preparedIntent the prepared local work the claim must do next.
	preparedIntent *preparedIntent
	// streamIdentity is the claim's durable command identity, from which
	// stream items derive idempotency keys. streamOrdinal counts the run's
	// stream directives in this replay.
	streamIdentity string
	streamOrdinal  int
	// inbox holds the run's inbound message streams.
	inbox *streamInbox
	// historyBudget is the live workflow task's history budget reading.
	historyBudget *historyBudgetRecord
}

type replayOptions struct {
	logger            *slog.Logger
	watch             *workflowWatch
	offline           bool
	payloadLimits     workerPayloadLimits
	behaviorFlags     *replayBehaviorFlags
	updateHandlers    map[string]registeredHandler[workflow.Context]
	signalHandlers    map[string]registeredHandler[workflow.Context]
	conditionBindings []interop.ConditionBinding
	taskID            string
	taskStarted       time.Time
	runID             string
	reader            replayPayloadReader
	turns             []workflowTaskTurn
	patchStates       map[string]stagedPatchState
	stagedPatchIDs    map[string]struct{} // the worker's SupportedPatchIDs
	cancellation      *cancellationReplay
	continuation      *recordedContinuation
	observeContext    bool
	closingTask       string

	// runOpen is set for a query or an update validation of a run that
	// isn't closed.
	runOpen        bool
	scopeHistory   *scopeHistory
	local          localRunner
	streamIdentity string
	historyBudget  *historyBudgetRecord
	// identity is the run's workflow and run ID that workflow code reads.
	identity workflowcontext.Identity
}

func replayWorkflow(ctx context.Context, history []historyEvent, start time.Time, input []byte, handler registeredHandler[workflow.Context], watch *workflowWatch) (replayResult, bool) {
	return runWorkflowReplay(ctx, history, start, input, handler, replayOptions{watch: watch})
}

func runWorkflowReplay(ctx context.Context, history []historyEvent, start time.Time, input []byte, handler registeredHandler[workflow.Context], options replayOptions) (replayResult, bool) {
	if options.closingTask == "" && len(history) != 0 {
		tail := history[len(history)-1]
		options.closingTask = workflowClosingTask(tail.Kind, tail.TaskID)
	}
	recorded, err := collectWorkflowHistory(ctx, history, options)
	if err != nil {
		return replayResult{err: err}, false
	}
	steps := recorded.steps
	if err := options.behaviorFlags.validate(); err != nil {
		return replayResult{err: err}, false
	}
	r := workflowReplay{
		taskContext: ctx, steps: steps, now: start, historySize: len(history),
		yielded: make(chan *workflowCommand), unwind: make(chan struct{}),
		watch: options.watch, offline: options.offline, observing: options.observeContext,
		payloadLimits: options.payloadLimits, reader: options.reader,
		behaviorFlags:  options.behaviorFlags,
		updateHandlers: options.updateHandlers, signalHandlers: options.signalHandlers,
		messages: recorded.log.messages, undelivered: recorded.log.undelivered(),
		taskID: options.taskID, taskStarted: options.taskStarted,
		conditionBindings: options.conditionBindings, turns: options.turns, patchStates: options.patchStates,
		cancellation: options.cancellation,
		scopes:       recorded.scopes, runOpen: options.runOpen,
		local: options.local, streamIdentity: options.streamIdentity,
		identity:      options.identity,
		historyBudget: options.historyBudget,
	}
	if r.observing && r.cancellation != nil && r.cancellation.delivery == 0 {
		// The workflow doesn't know of the request before its delivery, and
		// an observation can't ask for that. It reads the state at the wait.
		r.observedRequest, r.cancellation = r.cancellation.request, nil
	}
	if origin, ok := scheduleOrigin(history); ok {
		r.scheduleOrigin = &origin
	}
	r.inbox = seedStreamInbox(ctx, options.reader, history)
	for _, step := range steps {
		if step.selection.index == 0 && step.selectionHistory != nil && step.selectionHistory.cancelledAt != 0 {
			r.cancelSelections = append(r.cancelSelections, step.selectionHistory)
		}
	}
	r.stagedPatchIDs = options.stagedPatchIDs
	if options.logger != nil && !options.offline {
		r.logHandler = options.logger.Handler()
		r.logGate = &workflowLogGate{task: ctx}
		r.refreshWorkflowLogging()
	}
	defer r.watch.stop()
	done := make(chan replayResult, 1)
	go func() {
		result := replayResult{err: errors.New("workflow coroutine ended without returning")}
		defer func() {
			value := recover()
			switch {
			case r.fault != nil:
				var uncovered *uncoveredStep
				result = replayResult{err: r.fault, workflowReturnedError: errors.As(r.fault, &uncovered)}
			case r.suspended:
				// A durable command has already been selected. The callback's
				// subsequent unwinding cannot replace it.
				result = replayResult{}
			case value != nil:
				result = replayResult{err: &workflowPanicError{value: value, stack: string(debug.Stack())}}
			}
			r.stopWorkflowLogging()
			done <- result
		}()
		result = r.invoke(input, handler)
	}()

	select {
	case result := <-done:
		close(r.unwind)
		result.prefix = r.prefix
		result.observation = r.observationView()
		result.messages = r.inbox.completion()
		return result, false
	case command := <-r.yielded:
		close(r.unwind)
		select {
		case result := <-done:
			if result.err != nil {
				return result, false
			}
			return replayResult{
				command: command, prefix: r.prefix, cancellationIntent: r.cancellationIntent, scopeIntent: r.scopeIntent,
				preparedIntent: r.preparedIntent,
				observation:    r.observationView(),
				messages:       r.inbox.completion(),
			}, false
		case <-ctx.Done():
			return replayResult{err: ctx.Err()}, true
		}
	case <-ctx.Done():
		close(r.unwind)
		return replayResult{err: ctx.Err()}, true
	}
}

// observationView is the state a query or update validator observes: the
// last operation's values, the replayed clock and the run's identity.
func (r *workflowReplay) observationView() workflow.ReadOnlyContext {
	view := workflowcontext.Snapshot(workflowcontext.ReadOnlyContext(r.operationContext), r.now)
	return workflow.ReadOnlyContext(workflowcontext.ViewWithIdentity(view, r.identity))
}

func (r *workflowReplay) invoke(input []byte, handler registeredHandler[workflow.Context]) replayResult {
	ctx := workflowcontext.WithRuntime(func() time.Time { return r.now }, r.sleep, r.callActivity, r.continueAsNew, r.sideEffect, r.awaitSignal, r.watch.pause)
	ctx = workflowcontext.WithIdentity(ctx, r.identity)
	ctx = workflowcontext.WithOfflineReplay(ctx, r.offline)
	if r.scheduleOrigin != nil {
		ctx = workflowcontext.WithScheduleOrigin(ctx, *r.scheduleOrigin)
	}
	ctx = workflowcontext.WithInterruption(ctx, func() bool { return r.suspended || r.fault != nil })
	if r.logHandler != nil {
		ctx = workflowcontext.WithLogger(ctx, r.logGate.logger(r.logHandler))
	}
	ctx = workflowcontext.WithScopeRuntime(ctx, r.scopeRuntime())
	ctx = workflowcontext.WithConditionRuntime(ctx, r.awaitCondition)
	ctx = workflowcontext.WithChildRuntime(ctx, r.callChildWorkflow)
	ctx = workflowcontext.WithLocalActivityRuntime(ctx, r.callLocalActivity)
	ctx = workflowcontext.WithStreamRuntime(ctx, r.emitStream)
	ctx = workflowcontext.WithExternalSignalRuntime(ctx, r.signalExternal)
	ctx = workflowcontext.WithServiceOperationRuntime(ctx, r.callServiceOperation)
	ctx = workflowcontext.WithMetadataRuntime(ctx, r.upsertMetadata)
	ctx = workflowcontext.WithMessageRuntime(ctx, r.receiveMessages)
	ctx = workflowcontext.WithHistoryBudgetRuntime(ctx, r.readHistoryBudget)
	ctx = workflowcontext.WithParallelRuntime(ctx, r.parallel)
	ctx = workflowcontext.WithSelectionRuntime(ctx, r.selectMembers)
	ctx = workflowcontext.WithPatchRuntime(ctx, func(id string, source workflowcontext.Source) (bool, error) {
		return r.stagedPatch(id, r.currentTurn(), r.patchState(id), source)
	})
	ctx = workflowcontext.WithGetVersionRuntime(ctx, r.getVersion)
	ctx = workflowcontext.WithContinuationRuntime(ctx, r.continueAsNewWith)
	if r.offline && len(r.turns) == 0 {
		ctx = workflowcontext.WithVersionReader(ctx, r.readRecordedVersion)
	}
	if r.observing || len(r.updateHandlers) != 0 || len(r.signalHandlers) != 0 {
		r.operationContext = workflow.ReadOnlyContext(ctx.ReadOnly())
		ctx = workflowcontext.ObserveOperations(ctx, func(view workflowcontext.ReadOnlyContext) {
			// Deferred workflow code may still try to call SDK operations while unwinding.
			if !r.suspended {
				r.operationContext = workflow.ReadOnlyContext(view)
			}
		})
	}
	result, err := handler.execute(workflow.Context(ctx), input, r.watch.run)
	if r.fault != nil || r.suspended {
		return replayResult{}
	}
	if r.cancellation != nil && r.cancellation.delivery != 0 && !r.cancellationApplied {
		return replayResult{err: errors.New("workflow did not reach its recorded cancellation boundary")}
	}
	if r.nextSelectionCancellation() != nil {
		return replayResult{err: errors.New("workflow returned without replaying a recorded selection cancellation")}
	}
	if err != nil {
		// Entry-argument decoding and result encoding are payload faults,
		// not workflow outcomes. They stay task failures.
		var inputError *handlerInputError
		var outputError *handlerOutputError
		returned := !errors.As(err, &inputError) && !errors.As(err, &outputError)
		result := replayResult{err: err, workflowReturnedError: returned && r.cursor == len(r.steps)}
		if result.workflowReturnedError {
			result.failedActivity = r.failedActivity(err)
		}
		return result
	}
	if r.cursor != len(r.steps) {
		site := workflowcontext.Source{File: handler.site.File, Line: handler.site.Line}
		return replayResult{err: shapeMismatch(r.cursor+1, "completion", r.steps[r.cursor].kind(),
			"recorded_commands_unconsumed", "workflow returned with unmatched command history", site)}
	}
	// The Server refuses a completion that leaves an update unanswered.
	if r.runMessages(0, 0) != nil {
		return replayResult{}
	}
	return replayResult{command: &workflowCommand{
		Type: "complete_workflow", Result: &avroEnvelope{Codec: "avro", Blob: base64.StdEncoding.EncodeToString(result)},
	}}
}

func (r *workflowReplay) sleep(duration time.Duration, source workflowcontext.Source) error {
	if err := r.canRun(); err != nil {
		return err
	}
	scope := r.takeScope()
	delay, err := r.timerDelay(duration)
	if err != nil {
		r.fault = err
		return err
	}
	if err := r.scopeMember(scope, "timer"); err != nil {
		return err
	}
	if err := r.beforeSchedule("timer", scope, source); err != nil {
		return err
	}
	if r.cursor == len(r.steps) {
		return r.yield(&workflowCommand{
			Type: "start_timer", Sequence: r.nextSequence(), DelaySeconds: delay, source: source, scopeCommand: memberScope(scope),
		})
	}

	step := r.steps[r.cursor]
	if step.selectionHistory != nil {
		return r.wrongCommand("timer", "activity/timer selection", source)
	}
	if step.parallelBarrier.base != 0 {
		return r.wrongCommand("timer", "parallel timers", source)
	}
	if step.kind() != "timer" {
		return r.wrongCommand("timer", step.kind(), source)
	}
	if err := r.sameScope(step, scope, "timer", source); err != nil {
		return err
	}
	if err := r.atWait(step, "timer", source); err != nil {
		return err
	}
	if step.resolved.IsZero() {
		return r.yield(nil)
	}
	return r.advance(step.resolved)
}

func (r *workflowReplay) timerDelay(duration time.Duration) (int64, error) {
	remainder := duration % time.Second
	if duration <= 0 || (remainder != 0 && !r.hasBehaviorFlag(timerCeilBehaviorFlag)) {
		return 0, errors.New("workflow timer requires a positive whole-second duration")
	}
	seconds := int64(duration / time.Second)
	if remainder != 0 {
		seconds++
	}
	return seconds, nil
}

func (r *workflowReplay) callActivity(name, arguments string, options workflowcontext.ActivityOptions, destination any, source workflowcontext.Source) error {
	if err := r.canRun(); err != nil {
		return err
	}
	scope := r.takeScope()
	if err := r.scopeMember(scope, "activity"); err != nil {
		return err
	}
	if err := r.beforeSchedule("activity", scope, source); err != nil {
		return err
	}
	if r.cursor == len(r.steps) {
		command := activityCommand(name, arguments, options, source)
		command.Sequence = r.nextSequence()
		command.scopeCommand = memberScope(scope)
		return r.yield(&command)
	}
	step := r.steps[r.cursor]
	if step.selectionHistory != nil {
		return r.wrongCommand("activity", "activity/timer selection", source)
	}
	if step.parallelBarrier.base != 0 {
		return r.wrongCommand("activity", "parallel activities", source)
	}
	if step.activity == nil || step.activity.local {
		return r.wrongCommand("activity", step.kind(), source)
	}
	if err := r.sameScope(step, scope, "activity", source); err != nil {
		return err
	}
	activity := step.activity
	if activity.name != name {
		r.fault = shapeMismatch(r.cursor+1, "activity "+name, "activity "+activity.name, "activity_identity_mismatch",
			"workflow changed the activity type", source)
		return r.fault
	}
	if err := r.checkArguments(activity, "activity", r.cursor+1, arguments, source); err != nil {
		return err
	}
	// A scoped abandon activity that finished before its scope's delivery
	// returns its outcome (Server #1808).
	if !step.abandonedOutcomeFirst() {
		if err := r.atWait(step, "activity", source); err != nil {
			return err
		}
	}
	if step.resolved.IsZero() {
		return r.yield(nil)
	}
	if activity.failure != nil {
		if err := r.advance(step.resolved); err != nil {
			return err
		}
		return activity.failure
	}
	if err := r.decodeActivityResult(activity, destination); err != nil {
		return err
	}
	return r.advance(step.resolved)
}

func activityCommand(name, arguments string, options workflowcontext.ActivityOptions, source workflowcontext.Source) workflowCommand {
	return workflowCommand{
		Type: "schedule_activity", ActivityType: name,
		Arguments: &avroEnvelope{Codec: "avro", Blob: arguments}, TaskQueue: options.TaskQueue,
		ActivityTimeouts: options.ActivityTimeouts, RetryPolicy: options.RetryPolicy,
		CancellationPolicy: options.CancellationPolicy, WorkerSession: options.WorkerSession, source: source,
	}
}

func (r *workflowReplay) decodeActivityResult(activity *activityStep, destination any) error {
	if err := activity.result.Decode(destination); err != nil {
		r.fault = &workflowHistoryDecodeError{
			event: "ActivityCompleted", sequence: activity.resultSequence, reason: "payload_type_mismatch", cause: err,
		}
		return r.fault
	}
	return nil
}

func (r *workflowReplay) canRun() error {
	if err := r.canExecute(); err != nil {
		return err
	}
	if next := r.nextSelectionCancellation(); next != nil && next.cancelCursor <= r.cursor {
		r.fault = errors.New("workflow advanced past its recorded selection cancellation")
		return r.fault
	}
	return r.runMessages(0, 0)
}

// currentTurn is the turn in which the workflow's code runs: the one that
// recorded the next step, or the last one.
func (r *workflowReplay) currentTurn() workflowTaskTurn {
	if len(r.turns) == 0 {
		return workflowTaskTurn{}
	}
	index := len(r.turns)
	if r.cursor < len(r.steps) {
		opened := r.steps[r.cursor].openedAt
		index = sort.Search(len(r.turns), func(i int) bool { return r.turns[i].HistoryStart >= opened })
	}
	return r.turns[max(index-1, 0)]
}

func (r *workflowReplay) canExecute() error {
	if r.suspended {
		return errWorkflowSuspended
	}
	if r.computingSideEffect && r.fault == nil {
		r.fault = errors.New("side effect callbacks cannot issue workflow commands")
	}
	if r.evaluatingCondition && r.fault == nil {
		r.fault = errors.New("condition predicates cannot issue workflow commands")
	}
	if r.runningParallel && r.fault == nil {
		r.fault = errors.New("parallel workflow branches must use their supplied context")
	}
	return r.fault
}

func (r *workflowReplay) nextSequence() int {
	authored := 0
	for _, command := range r.prefix {
		switch command.Type {
		case resolveConditionCommand, cancelSelectionCommand, "complete_update", "fail_update":
			// These settle something that history already has.
		default:
			authored++
		}
	}
	return r.cursor + authored + 1
}

func (r *workflowReplay) continueAsNew(arguments string, source workflowcontext.Source) error {
	return r.continueAsNewWith(arguments, workflowcontext.ContinuationOptions{}, source)
}

func (r *workflowReplay) continueAsNewWith(arguments string, options workflowcontext.ContinuationOptions, source workflowcontext.Source) error {
	if err := r.canRun(); err != nil {
		return err
	}
	if r.cursor != len(r.steps) {
		return r.wrongCommand("continue_as_new", r.steps[r.cursor].kind(), source)
	}
	return r.yield(&workflowCommand{
		Type: "continue_as_new", Sequence: r.nextSequence(),
		Arguments: &avroEnvelope{Codec: "avro", Blob: arguments}, source: source,
		WorkflowType: options.WorkflowType, TaskQueue: options.Queue, TargetBuild: options.TargetBuild,
	})
}

func (r *workflowReplay) wrongCommand(authored, recorded string, source workflowcontext.Source) error {
	fault := shapeMismatch(r.cursor+1, authored, recorded, "recorded_command_mismatch",
		fmt.Sprintf("workflow authored %s but history has %s", authored, recorded), source)
	fault.HistorySequence = r.steps[r.cursor].openedAt
	r.fault = fault
	return fault
}

func (step replayStep) kind() string {
	if step.scopeDelivery != nil && step.cancelledBeforeSchedule {
		return scopeOperationKind(step.scopeKind)
	}
	if step.cancelledBeforeSchedule {
		return step.cancellation.Kind
	}
	if step.scopeStep != nil {
		if step.scopeStep.request {
			return "scope cancellation request"
		}
		return "cancellation scope"
	}
	if step.activity != nil && step.activity.local {
		return "local activity"
	}
	if step.activity != nil {
		return "activity"
	}
	if step.child != nil {
		return "child workflow"
	}
	if step.sideEffect != nil {
		return "side effect"
	}
	if step.external != nil {
		return "external signal"
	}
	if step.service != nil {
		return "service operation"
	}
	if step.patch != nil {
		return "version marker"
	}
	if step.metadata != nil {
		return step.metadata.kind()
	}
	if step.signal != nil {
		return "signal"
	}
	if step.condition != nil {
		return "condition wait"
	}
	return "timer"
}

// advance leaves the current step at the given workflow time.
func (r *workflowReplay) advance(resolved time.Time) error {
	return r.advanceBy(1, resolved)
}

// advanceBy leaves the operation that the next count steps recorded. Handlers
// still see the time before it.
func (r *workflowReplay) advanceBy(count int, resolved time.Time) error {
	if err := r.runMessages(count, 0); err != nil {
		return err
	}
	if resolved.Before(r.now) {
		r.fault = errors.New("command history moved the replay clock backwards")
		return r.fault
	}
	r.now = resolved
	r.cursor += count
	r.skipHandlerRequests()
	r.refreshWorkflowLogging()
	return nil
}

// yield ends the workflow's part of the task at an operation that waits. By
// then the workflow has seen everything applied so far.
func (r *workflowReplay) yield(command *workflowCommand) error {
	if err := r.runMessages(len(r.steps)-r.cursor, 0); err != nil {
		return err
	}
	return r.suspend(command)
}

func (r *workflowReplay) suspend(command *workflowCommand) error {
	r.stopWorkflowLogging()
	r.suspended = true
	select {
	case r.yielded <- command:
		<-r.unwind
	case <-r.unwind:
	}
	return errWorkflowSuspended
}

// activityFailureBoundary identifies the activity step whose recorded
// failure the workflow returned.
type activityFailureBoundary struct {
	sequence    int
	executionID string
}

// failedActivity finds the step whose recorded activity failure err holds.
// Native records the step on WorkflowFailed only when that failure is the
// run's last event, which makes the run redrivable from it.
func (r *workflowReplay) failedActivity(err error) *activityFailureBoundary {
	var failure *durableworkflow.ActivityError
	if !errors.As(err, &failure) || failure.ActivityExecutionID == "" {
		return nil
	}
	for index := r.cursor - 1; index >= 0; index-- {
		if activity := r.steps[index].activity; activity != nil && activity.failure == failure {
			return &activityFailureBoundary{sequence: index + 1, executionID: failure.ActivityExecutionID}
		}
	}
	return nil
}
