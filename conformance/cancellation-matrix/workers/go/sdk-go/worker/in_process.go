package worker

import (
	"cmp"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/worker/internal/failure"
	"go.durable-workflow.com/sdk/workflow"
)

// InProcessRun contains a typed workflow result and a synthetic history. Complete
// histories support ReplayExport and ReplayDirectory. If execution stops before
// the workflow finishes, History contains the recorded prefix for inspection.
// Result is meaningful only when a workflow completes successfully.
type InProcessRun[Out any] struct {
	Result  Out
	History []byte
	// SentSignals are the signals that the workflow sent to other workflows.
	SentSignals []InProcessSentSignal
}

// RunWorkflowInProcess runs a workflow with the worker's replay engine, a
// virtual clock and the caller's activity fakes. Give each parallel test its
// own Registry.
//
// Timers and the waiting time between retries pass at once on the virtual
// clock. An activity runs its fake and ends at once. If a fake returns an
// error, it runs again as the call's retry policy says. The last error reaches
// the workflow as a [durableworkflow.ActivityError], as it does on a Server.
// Fakes take no time, so an activity's deadlines never pass.
//
// Options say what else happens: [InProcessSignal], [InProcessCancellation],
// [InProcessChild], [InProcessNeverFinishes] and [InProcessExternalSignal]. If
// the workflow continues as new, its next run follows, and the result and the
// history are those of the last run. Without an option, a workflow that waits
// for a signal returns an error that says what it waits for.
//
// These need a Server; test them with the workflowtest module: queries and
// updates, the cancellation of a scope, streams and service operations.
//
// An error returned by the workflow fails the run, and the run's History
// records that failure. Errors after the workflow starts also return the
// history recorded so far.
func RunWorkflowInProcess[In, Out any](
	ctx context.Context, registry *Registry, ref dw.WorkflowRef[In, Out], input In, startTime time.Time, options ...InProcessOption,
) (result InProcessRun[Out], runErr error) {
	startTime = startTime.UTC()
	if startTime.IsZero() || startTime.Year() < 1 || startTime.Year() > 9999 {
		return result, errors.New("in-process workflow requires a serializable start time")
	}
	registered, err := registry.declaration()
	if err != nil {
		return result, err
	}
	workflowType := names.TrimWire(ref.Name())
	if _, found := registered.WorkflowHandlers[workflowType]; !found {
		return result, fmt.Errorf("in-process workflow %q is not registered", workflowType)
	}
	value, err := avro.ValueOf(input)
	if err != nil {
		return result, fmt.Errorf("encode in-process workflow input: %w", err)
	}
	arguments, err := avro.EncodeBlob(avro.Array(value))
	if err != nil {
		return result, fmt.Errorf("encode in-process workflow argument envelope: %w", err)
	}
	plan := inProcessPlan{children: map[string]childFake{}, open: map[string]bool{}, external: map[string]*workflow.ExternalSignalError{}}
	for _, option := range options {
		if err := option(&plan); err != nil {
			return result, err
		}
	}
	slices.SortStableFunc(plan.inputs, func(left, right inProcessInput) int { return cmp.Compare(left.after, right.after) })
	if err := ctx.Err(); err != nil {
		return result, err
	}
	ctx, cancel := replayExecutionContext(ctx)
	defer cancel()
	ended, err := runInProcess(ctx, registered, plan, workflowType, arguments, startTime)
	result.History, result.SentSignals = ended.export, ended.sent
	if err != nil {
		return result, err
	}
	blob, err := base64.StdEncoding.DecodeString(ended.result)
	if err != nil {
		return result, err
	}
	if err := avro.Unmarshal(blob, &result.Result); err != nil {
		return result, fmt.Errorf("decode in-process workflow result: %w", err)
	}
	return result, nil
}

// inProcessOutcome is how the last run of an in-process workflow ended.
type inProcessOutcome struct {
	result string
	export []byte
	sent   []InProcessSentSignal
}

// runInProcess runs the workflow and the runs that continue it as new.
func runInProcess(ctx context.Context, registered registryDeclaration, plan inProcessPlan, workflowType, arguments string, at time.Time) (inProcessOutcome, error) {
	budget := inProcessTaskLimit
	workflowID := inProcessRunID(workflowType, at, arguments)
	var sent []InProcessSentSignal
	for begin := at; ; {
		run := &inProcessRun{
			inProcessHistory: inProcessHistory{
				workflowID: workflowID, runID: inProcessRunID(workflowType, at, arguments), fakeErrors: map[string]error{},
			},
			ctx: ctx, workflowType: workflowType, registered: registered, plan: plan, now: at, begin: begin,
			open: map[int]*inProcessStep{}, reached: map[string]string{}, sent: sent,
		}
		next, outcome, err := run.execute(workflowType, arguments, &budget)
		if next == nil || err != nil {
			outcome.sent = run.sent
			return outcome, err
		}
		if next.WorkflowType != "" {
			workflowType = next.WorkflowType
		}
		arguments, at, plan, sent = next.Arguments.Blob, run.now, run.plan, run.sent
		if _, found := registered.WorkflowHandlers[workflowType]; !found {
			return outcome, fmt.Errorf("in-process workflow %q is not registered", workflowType)
		}
	}
}

// execute runs one run to its end. It returns the command that continues it as
// new, if there is one.
func (run *inProcessRun) execute(workflowType, arguments string, budget *int) (next *workflowCommand, outcome inProcessOutcome, runErr error) {
	startedAt := run.now
	frame, err := inProcessInputFrame(arguments, run.registered.WorkflowHandlers[workflowType].unitInput)
	if err != nil {
		return nil, outcome, err
	}
	started := map[string]string{"workflow_type": workflowType}
	for _, kind := range []string{"StartAccepted", "WorkflowStarted"} {
		if err := run.record(kind, run.now, started); err != nil {
			return nil, outcome, err
		}
	}
	closed := false
	defer func() {
		if runErr == nil || closed {
			return
		}
		prefix, err := run.export(workflowType, startedAt, arguments, "", nil)
		if err != nil {
			runErr = errors.Join(runErr, err)
			return
		}
		outcome.export = prefix
	}()
	for {
		if err := run.ctx.Err(); err != nil {
			return nil, outcome, err
		}
		if *budget--; *budget < 0 {
			return nil, outcome, fmt.Errorf("the in-process workflow didn't end within %d workflow tasks", inProcessTaskLimit)
		}
		replayed, err := run.replay(workflowType, startedAt, frame)
		if err != nil {
			return nil, outcome, err
		}
		if replayed.err != nil && !replayed.workflowReturnedError {
			return nil, outcome, replayed.err
		}
		if boundary := replayed.cancellationIntent; boundary != nil {
			if err := run.recordCommands(replayed.prefix); err != nil {
				return nil, outcome, err
			}
			if err := run.deliverCancellation(*boundary); err != nil {
				return nil, outcome, err
			}
			continue
		}
		commands := replayed.prefix
		var last *workflowCommand
		if command := replayed.command; command != nil {
			switch command.Type {
			case "complete_workflow", "continue_as_new":
				last = command
			default:
				commands = append(slices.Clone(commands), *command)
			}
		}
		if err := run.recordCommands(commands); err != nil {
			return nil, outcome, errors.Join(replayed.err, err)
		}
		if replayed.err != nil {
			closed = true
			if run.delivered {
				if err := run.recordCancelled(replayed.err); err != nil {
					return nil, outcome, err
				}
				outcome.export, err = run.export(workflowType, startedAt, arguments, "", nil)
				return nil, outcome, errors.Join(run.withFakeError(replayed.err), err)
			}
			report := workflowRunFailure(replayed.err)
			outcome.export, err = run.export(workflowType, startedAt, arguments, "", &report)
			if err != nil {
				return nil, outcome, errors.Join(replayed.err, err)
			}
			return nil, outcome, run.withFakeError(replayed.err)
		}
		if last != nil && last.Type == "continue_as_new" {
			return last, outcome, run.record("WorkflowContinuedAsNew", run.now, map[string]any{
				"sequence": run.nextSequence(), "closed_reason": "continued",
			})
		}
		if last != nil && run.delivered {
			// A cancelled run ends cancelled, whatever the workflow returns.
			if err := run.recordCancelled(nil); err != nil {
				return nil, outcome, err
			}
			closed = true
			outcome.result = last.Result.Blob
			outcome.export, err = run.export(workflowType, startedAt, arguments, "", nil)
			return nil, outcome, err
		}
		if last != nil {
			if err := run.record("WorkflowCompleted", run.now, map[string]*avroEnvelope{"output": last.Result}); err != nil {
				return nil, outcome, err
			}
			closed = true
			outcome.result = last.Result.Blob
			outcome.export, err = run.export(workflowType, startedAt, arguments, last.Result.Blob, nil)
			return nil, outcome, err
		}
		if intent := replayed.preparedIntent; intent != nil {
			if err := run.openLocals(intent); err != nil {
				return nil, outcome, err
			}
			commands = nil
		}
		if replayed.scopeIntent != nil {
			if err := run.openScope(replayed.scopeIntent); err != nil {
				return nil, outcome, err
			}
			continue
		}
		waits := len(commands) == 0
		if command := replayed.command; command != nil && (!run.cancelled || run.delivered) {
			waits = opensStep(command.Type)
		}
		if !waits {
			// The commands are recorded now, so replay again.
			continue
		}
		if err := run.goOn(); err != nil {
			return nil, outcome, err
		}
	}
}

// replay runs one workflow task.
func (run *inProcessRun) replay(workflowType string, startedAt time.Time, frame []byte) (replayResult, error) {
	options := replayOptions{
		local:          &inProcessLocal{ctx: run.ctx, registered: run.registered, fakeErrors: run.fakeErrors, offset: run.nextSequence()},
		identity:       workflowcontext.Identity{WorkflowID: run.workflowID, RunID: run.runID},
		runID:          run.runID,
		signalHandlers: run.registered.SignalHandlers[workflowType],
		updateHandlers: run.registered.UpdateHandlers[workflowType],
		taskStarted:    run.now,
	}
	if run.cancelled {
		cancellation, err := readCancellationHistory(run.events, run.runID)
		if err != nil {
			return replayResult{}, err
		}
		options.cancellation = cancellation
	}
	result, _ := runWorkflowReplay(run.ctx, run.events, startedAt, frame, run.registered.WorkflowHandlers[workflowType], options)
	return result, nil
}

// inProcessInputFrame is the handler's input from a list of one argument.
func inProcessInputFrame(arguments string, unitInput bool) ([]byte, error) {
	value, err := avro.DecodeBlob(arguments)
	if err != nil {
		return nil, fmt.Errorf("decode in-process workflow input: %w", err)
	}
	items, listed := value.Items()
	if !listed {
		return nil, errors.New("in-process workflow input isn't a list of arguments")
	}
	return positionalArgumentFrame(items, unitInput)
}

type inProcessHistory struct {
	workflowID string
	runID      string
	fakeErrors map[string]error // by attempt ID
	events     []historyEvent
	activities []map[string]any
	timers     []map[string]any
}

func (history *inProcessHistory) record(kind string, at time.Time, payload any) error {
	body, err := json.Marshal(payload)
	if err != nil {
		return fmt.Errorf("record in-process %s: %w", kind, err)
	}
	history.events = append(history.events, historyEvent{
		ID: fmt.Sprintf("%s-%d", history.runID, len(history.events)+1), Sequence: len(history.events) + 1, Kind: kind, Recorded: at, Payload: body,
	})
	return nil
}

// withFakeError adds the fake's own error to an activity error that the
// workflow returned, because an ActivityError's text doesn't say what failed.
func (history *inProcessHistory) withFakeError(returned error) error {
	var activity *dw.ActivityError
	if !errors.As(returned, &activity) {
		return returned
	}
	fake := history.fakeErrors[activity.AttemptID]
	if fake == nil {
		return returned
	}
	return fmt.Errorf("%w: activity fake %q: %w", returned, activity.ActivityType, fake)
}

func inProcessAttemptID(prefix string, activity, number int) string {
	if number == 1 {
		return fmt.Sprintf("%s-%d", prefix, activity)
	}
	return fmt.Sprintf("%s-%d-%d", prefix, activity, number)
}

// inProcessFailure is what a worker would report for the fake's error, and
// whether the retry policy allows another attempt.
func inProcessFailure(failed error, policy *workflowcontext.ActivityRetryPolicy, number int) (failure.Application, bool) {
	report, _, applicationReport := classifyActivityFailure(failed)
	if applicationReport {
		report.Causes = failure.PortableChain(failed)
	}
	if policy == nil || policy.MaxAttempts != 0 && number >= policy.MaxAttempts || report.NonRetryable {
		return report, false
	}
	return report, !slices.Contains(policy.NonRetryableErrorTypes, report.Type)
}

func inProcessFailureFields(activity map[string]any, attemptID string, report failure.Application) map[string]any {
	fields := maps.Clone(activity)
	fields["failure_id"] = attemptID + "-failure"
	fields["failure_category"], fields["exception_class"] = "activity", "ApplicationError"
	fields["exception_type"], fields["message"] = report.Type, report.Message
	fields["non_retryable"], fields["exception"] = report.NonRetryable, report
	return fields
}

// inProcessLocal runs a local activity's fake inline. A failed fake runs again
// as its retry policy says. The waits take no time, because a local activity
// doesn't advance the workflow's clock.
type inProcessLocal struct {
	ctx        context.Context
	registered registryDeclaration
	fakeErrors map[string]error
	offset     int // keeps attempt IDs apart across workflow tasks
}

func (local *inProcessLocal) run(name, arguments string, options workflowcontext.ActivityOptions, index int) (localOutcome, error) {
	handler, found := local.registered.ActivityHandlers[name]
	if !found {
		return localOutcome{}, fmt.Errorf("no in-process activity fake is registered for %q", name)
	}
	envelope, err := json.Marshal(avroEnvelope{Codec: "avro", Blob: arguments})
	if err != nil {
		return localOutcome{}, err
	}
	command := workflowCommand{
		Type: localActivityCommand, ActivityType: name, Arguments: &avroEnvelope{Codec: "avro", Blob: arguments},
		RetryPolicy: options.RetryPolicy, ActivityTimeouts: options.ActivityTimeouts,
	}
	for number := 1; ; number++ {
		attemptID := inProcessAttemptID("local-attempt", local.offset+index, number)
		info := ActivityAttemptInfo{ActivityInfo: ActivityInfo{AttemptID: attemptID, AttemptNumber: number}, ActivityType: name}
		result, failed := invokeActivity(context.WithValue(local.ctx, activityInfoKey{}, info.ActivityInfo), handler,
			&activityClaim{PayloadCodec: "avro", Arguments: envelope}, replayPayloadReader{}, nil, info)
		if err := local.ctx.Err(); err != nil {
			return localOutcome{}, err
		}
		attempt := localAttemptReport{AttemptID: attemptID, AttemptNumber: number, Outcome: "completed", Heartbeats: []localHeartbeat{}}
		if failed == nil {
			value, err := avro.DecodeValue(result)
			if err != nil {
				return localOutcome{}, fmt.Errorf("decode in-process local activity result: %w", err)
			}
			command.Outcome, command.Attempts = "completed", append(command.Attempts, attempt)
			command.Result = &avroEnvelope{Codec: "avro", Blob: base64.StdEncoding.EncodeToString(result)}
			return localOutcome{command: command, result: value}, nil
		}
		local.fakeErrors[attemptID] = failed
		report, retried := inProcessFailure(failed, options.RetryPolicy, number)
		attempt.Outcome, attempt.Message, attempt.ExceptionType, attempt.NonRetryable = "failed", report.Message, report.Type, &report.NonRetryable
		command.Attempts = append(command.Attempts, attempt)
		if retried {
			continue
		}
		command.Outcome, command.Message, command.ExceptionType, command.NonRetryable = "failed", report.Message, report.Type, &report.NonRetryable
		cause := &dw.ApplicationError{Type: report.Type, Message: report.Message, NonRetryable: report.NonRetryable}
		if report.Details != nil {
			value, err := avro.DecodeBlob(report.Details.Blob)
			if err != nil {
				return localOutcome{}, fmt.Errorf("decode in-process local activity failure details: %w", err)
			}
			command.FailureDetails, cause.Details = report.Details, value.Interface()
		}
		return localOutcome{command: command, failure: &dw.ActivityError{ActivityType: name, AttemptID: attemptID, Cause: cause}}, nil
	}
}

// recordPrefix records the commands that a workflow task collected before its
// last one.
func (history *inProcessHistory) recordPrefix(at time.Time, prefix []workflowCommand) error {
	for index := range prefix {
		command := &prefix[index]
		var err error
		switch command.Type {
		case localActivityCommand:
			err = history.recordLocalActivity(at, command)
		case versionMarkerCommand:
			err = history.record("VersionMarkerRecorded", at, map[string]any{
				"sequence": history.nextSequence(), "change_id": command.ChangeID, "version": command.Version,
				"min_supported": command.MinSupported, "max_supported": command.MaxSupported,
			})
		case "record_side_effect":
			err = history.record("SideEffectRecorded", at, map[string]any{"sequence": history.nextSequence(), "result": command.Result})
		case memoUpsertCommand:
			err = history.record("MemoUpserted", at, map[string]any{"sequence": history.nextSequence(), "entries": command.Entries})
		case searchAttributeUpsertCommand:
			err = history.record("SearchAttributesUpserted", at, map[string]any{
				"sequence": history.nextSequence(), "attributes": command.Attributes, "attribute_types": command.AttributeTypes,
			})
		default:
			err = fmt.Errorf("in-process workflow does not support command %q", command.Type)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

func (history *inProcessHistory) nextSequence() int {
	sequence := 1
	for _, event := range history.events {
		switch event.Kind {
		case "TimerScheduled":
			// A condition's timeout belongs to the condition.
			if !strings.Contains(string(event.Payload), `"timer_kind":"condition_timeout"`) {
				sequence++
			}
		case "ActivityScheduled", "ChildWorkflowScheduled", "SignalWaitOpened", "ConditionWaitOpened", "ExternalSignalRequested", scopeOpenedEvent, "VersionMarkerRecorded", "SideEffectRecorded", "MemoUpserted", "SearchAttributesUpserted":
			sequence++
		}
	}
	return sequence
}

// recordLocalActivity records a local activity as Native does: its schedule,
// each attempt and its outcome, marked local, at one instant.
func (history *inProcessHistory) recordLocalActivity(at time.Time, command *workflowCommand) error {
	sequence := history.nextSequence()
	activityID := fmt.Sprintf("activity-%d", sequence)
	fields := map[string]any{
		"sequence": sequence, "activity_type": command.ActivityType, "activity_execution_id": activityID,
		"execution_mode": "local", "local_activity": true,
		"activity": map[string]any{"execution_mode": "local", "arguments": command.Arguments},
	}
	if command.RetryPolicy != nil {
		fields["activity"].(map[string]any)["retry_policy"] = command.RetryPolicy
	}
	if err := history.record("ActivityScheduled", at, fields); err != nil {
		return err
	}
	delete(fields, "activity")
	attempts := make([]map[string]any, len(command.Attempts))
	for index, attempt := range command.Attempts {
		fields["activity_attempt_id"] = attempt.AttemptID
		if err := history.record("ActivityStarted", at, fields); err != nil {
			return err
		}
		attempts[index] = map[string]any{"id": attempt.AttemptID, "status": attempt.Outcome, "started_at": at, "closed_at": at}
		last := index == len(command.Attempts)-1
		if last && attempt.Outcome == "completed" {
			fields["result"] = command.Result
			if err := history.record("ActivityCompleted", at, fields); err != nil {
				return err
			}
			continue
		}
		report := failure.Application{Type: attempt.ExceptionType, Message: attempt.Message, NonRetryable: *attempt.NonRetryable}
		kind := "ActivityRetryScheduled"
		if last {
			kind, report.Details = "ActivityFailed", command.FailureDetails
		}
		if err := history.record(kind, at, inProcessFailureFields(fields, attempt.AttemptID, report)); err != nil {
			return err
		}
	}
	history.activities = append(history.activities, map[string]any{
		"id": activityID, "sequence": sequence, "activity_type": command.ActivityType, "execution_mode": "local",
		"status": command.Outcome, "payload_codec": "avro", "arguments": command.Arguments, "result": command.Result,
		"created_at": at, "started_at": at, "closed_at": at, "attempt_count": len(attempts),
		"current_attempt_id": attempts[len(attempts)-1]["id"], "attempts": attempts,
	})
	return nil
}
