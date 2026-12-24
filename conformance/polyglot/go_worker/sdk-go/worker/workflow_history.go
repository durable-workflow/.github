package worker

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	payloadcodec "go.durable-workflow.com/sdk/payload"
)

type stepEvent struct {
	workflowPatchMarker
	parallelGroup
	signalPayload
	conditionFields
	childHistory
	ConditionID        string          `json:"condition_wait_id"`
	Occurrence         string          `json:"condition_wait_occurrence_id"`
	ConditionSignalID  string          `json:"workflow_signal_id"`
	TimerKind          string          `json:"timer_kind"`
	FireAt             time.Time       `json:"fire_at"`
	Index              int             `json:"sequence"`
	TimerID            string          `json:"timer_id"`
	Delay              int64           `json:"delay_seconds"`
	ActivityID         string          `json:"activity_execution_id"`
	Activity           string          `json:"activity_type"`
	AttemptID          string          `json:"activity_attempt_id"`
	LocalActivity      bool            `json:"local_activity"`
	ExecutionMode      string          `json:"execution_mode"`
	Result             json.RawMessage `json:"result"`
	FailureID          string          `json:"failure_id"`
	FailureReason      string          `json:"failure_reason"`
	ExceptionType      string          `json:"exception_type"`
	ExceptionClass     string          `json:"exception_class"`
	Message            string          `json:"message"`
	NonRetryable       bool            `json:"non_retryable"`
	TimeoutKind        string          `json:"timeout_kind"`
	CancellationReason string          `json:"cancellation_reason"`
	Exception          struct {
		Details json.RawMessage `json:"details"`
		Causes  json.RawMessage `json:"causes"`
	} `json:"exception"`
	Execution        activitySchedule `json:"activity"`
	ReusedFromRunID  string           `json:"reused_from_run_id"`
	ReusedRecordedAt time.Time        `json:"reused_recorded_at"`
	// GroupCancellation names the first failure of the cancel_remaining
	// group that cancelled this member.
	GroupCancellation groupCancellationCause `json:"parallel_group_cancellation"`
}

type workflowHistoryDecodeError struct {
	event    string
	sequence int
	reason   string
	// value names what was read, such as a signal and the Go type it should fit.
	value string
	cause error
}

func (err *workflowHistoryDecodeError) Error() string {
	if err.value != "" {
		return fmt.Sprintf("decode %s of %s at history sequence %d: %v", err.value, err.event, err.sequence, err.cause)
	}
	return fmt.Sprintf("decode %s payload at history sequence %d: %v", err.event, err.sequence, err.cause)
}

// place describes the failure without the decoder's text.
func (err *workflowHistoryDecodeError) place() string {
	value := err.value
	if value == "" {
		value = "its payload"
	}
	return fmt.Sprintf("%s at history sequence %d: %s can't be read. Send values of the type that the workflow expects; "+
		"for this run, change the workflow to accept the recorded value", err.event, err.sequence, value)
}

func signalValue(name string, destination any) string {
	return fmt.Sprintf("signal %q as %s", name, strings.TrimPrefix(fmt.Sprintf("%T", destination), "*"))
}

func (err *workflowHistoryDecodeError) Unwrap() error {
	return err.cause
}

// collectWorkflowSteps projects authored commands and their physical waits from canonical history.
func collectWorkflowSteps(ctx context.Context, history []historyEvent, options replayOptions) ([]replayStep, error) {
	recorded, err := collectWorkflowHistory(ctx, history, options)
	return recorded.steps, err
}

// recordedWorkflowHistory is the replay projection of a run's history: its
// authored commands, and its signals and updates.
type recordedWorkflowHistory struct {
	steps  []replayStep
	log    *messageLog
	scopes *scopeHistory
}

func collectWorkflowHistory(ctx context.Context, history []historyEvent, options replayOptions) (recordedWorkflowHistory, error) {
	scopes, err := readScopeHistory(history, options.runID)
	if err != nil {
		return recordedWorkflowHistory{}, err
	}
	options.scopeHistory = scopes
	steps, log, err := collectHistory(ctx, history, options)
	if err != nil {
		return recordedWorkflowHistory{}, err
	}
	return recordedWorkflowHistory{steps: steps, log: log, scopes: scopes}, nil
}

func collectHistory(ctx context.Context, history []historyEvent, options replayOptions) ([]replayStep, *messageLog, error) {
	start, err := workflowStartLength(history)
	if err != nil {
		return nil, nil, err
	}
	redrive, err := readRedriveStart(history[start-1])
	if err != nil {
		return nil, nil, err
	}
	var steps []replayStep
	log := newMessageLog()
	var timerCancelled bool
	groupTimers := make(map[int]bool)
	closeCleanup := runCloseCleanupStart(history, options.closingTask)
	flagPositions := make(map[int]struct{})
	if flags := options.behaviorFlags; flags != nil {
		for _, activation := range flags.activations {
			flagPositions[activation.effectiveHistoryFrom] = struct{}{}
		}
	}
	// Scope cancellation requests that an update handler recorded while an
	// operation was open. They join the steps after that operation's events.
	var heldRequests []replayStep
	for i, event := range history {
		if event.Sequence != i+1 {
			return nil, nil, errors.New("workflow history sequence is incomplete or reordered")
		}
	}
	order := newReplayOrder(history, start)
	for order.more() {
		i := order.next()
		event := history[i]
		var payload stepEvent
		if err := json.Unmarshal(event.Payload, &payload); err != nil {
			return nil, nil, errors.New("invalid workflow history payload")
		}
		if payload.ReusedFromRunID != "" || !payload.ReusedRecordedAt.IsZero() {
			if redrive == nil || payload.ReusedFromRunID != redrive.Predecessor || payload.ReusedRecordedAt.IsZero() {
				return nil, nil, errors.New("reused workflow history has inconsistent redrive provenance")
			}
			event.Recorded = payload.ReusedRecordedAt
		}
		if event.Kind == "CancellationScopeOpened" && awaitsSignal(steps) && order.signalFirst(i, steps) {
			continue
		}
		if len(heldRequests) != 0 && payload.Index > len(steps) {
			steps, heldRequests = append(steps, heldRequests...), nil
		}
		if handled, err := collectScopeEvent(event, options.scopeHistory, &steps, &heldRequests); handled {
			if err != nil {
				return nil, nil, err
			}
			log.keepUnread(steps)
			continue
		}
		if settledByScope(event, steps) || settledByRunCancellation(event, steps) {
			continue
		}
		if cancellation := options.cancellation; cancellation != nil {
			switch event.Sequence {
			case cancellation.request, cancellation.cleanupStarted():
				continue
			case cancellation.delivery:
				steps, err = cancellation.bind(steps, timerCancelled, groupTimers)
				if err != nil {
					return nil, nil, err
				}
				log.keepUnread(steps)
				continue
			}
			underRequest := event.CommandID == cancellation.cause.RequestID
			if underRequest && cancellation.delivery != 0 && event.Sequence > cancellation.delivery && !cancellation.covers(payload.Index) &&
				(event.Kind == "TimerCancelled" || event.Kind == "ActivityCancelled") {
				// The cleanup stopped this step. The Server names the request on it all the same.
				event.CommandID, underRequest = "", false
			}
			if event.Kind == "TimerCancelled" && payload.TimerKind == "" && underRequest && cancellation.Kind == "parallel" {
				if err := cancellation.checkGroupTimer(event, payload, steps, groupTimers); err != nil {
					return nil, nil, err
				}
				groupTimers[payload.Index] = true
				continue
			}
			if event.Kind == "TimerCancelled" && payload.TimerKind == "condition_timeout" && underRequest && cancellation.Kind == "parallel" {
				// The delivery at the group ends its conditions.
				continue
			}
			if event.Kind == "TimerFired" && groupTimers[payload.Index] {
				return nil, nil, errors.New("workflow timer fired after its recorded group cancellation")
			}
			if event.Kind == "TimerCancelled" && underRequest && (payload.TimerKind == "" || payload.TimerKind == "condition_timeout") {
				if timerCancelled {
					return nil, nil, errors.New("workflow cancellation repeats its recorded timer cancellation")
				}
				if err := cancellation.checkTimer(event, payload, steps); err != nil {
					return nil, nil, err
				}
				timerCancelled = true
				continue
			}
			if timerCancelled && event.Kind == "TimerFired" && payload.Index == cancellation.Operation {
				return nil, nil, errors.New("workflow timer fired after its recorded cancellation")
			}
		}
		if payload.TimerKind == "condition_timeout" {
			if err := recordConditionEvent(event, payload, steps, log); err != nil {
				return nil, nil, err
			}
			continue
		}
		switch event.Kind {
		case sdkBehaviorFlagActivation:
			if _, bound := flagPositions[event.Sequence]; !bound {
				return nil, nil, errors.New("SDK behavior flag activation has no validated workflow turn")
			}
			continue
		case "StartAccepted":
			// Signal-with-start, or a start with the use-existing duplicate
			// policy, records the returned start on the open run. It authors
			// nothing, and the signal it admitted follows as its own receipt.
			var start struct {
				Outcome string `json:"outcome"`
			}
			if json.Unmarshal(event.Payload, &start) != nil || start.Outcome != "returned_existing_active" {
				return nil, nil, errors.New("workflow history repeats its start")
			}
			continue
		case "StartRejected":
			// A start refused as a duplicate, under either duplicate policy,
			// records the refusal on the run it found. It authors nothing.
			var start struct {
				Outcome string `json:"outcome"`
			}
			if json.Unmarshal(event.Payload, &start) != nil || start.Outcome != "rejected_duplicate" {
				return nil, nil, errors.New("workflow history records an unknown start refusal")
			}
			continue
		case "RepairRequested":
			// A control-plane repair can replace the delivering task while
			// leaving the authored commands and their inputs intact.
			continue
		case "ScheduleTriggered":
			// A schedule records the fire that started this run in the run's
			// own history. It authors nothing; scheduleOrigin reads it.
			continue
		case "SelectionResolved":
			if err := recordSelectionWinner(history, event, steps); err != nil {
				return nil, nil, err
			}
		case "SelectionOperationCancelled":
			if err := recordSelectionCancellation(event, steps); err != nil {
				return nil, nil, err
			}
		case "MessageCursorAdvanced", "UpdateRejected":
			continue
		case "SignalReceived":
			if err := log.receiveSignal(event, payload.signalPayload); err != nil {
				return nil, nil, err
			}
		case "SignalApplied":
			if err := log.applySignal(event, payload.signalPayload, steps); err != nil {
				return nil, nil, err
			}
		case "UpdateAccepted", "UpdateApplied", "UpdateCompleted":
			if err := log.recordUpdate(event, steps); err != nil {
				return nil, nil, err
			}
		case "ConditionWaitSatisfied":
			if err := recordConditionEvent(event, payload, steps, log); err != nil {
				return nil, nil, err
			}
		case "ExternalSignalDelivered", "ExternalSignalFailed":
			if len(steps) == 0 {
				return nil, nil, errors.New("external signal outcome has no recorded request")
			}
			if err := steps[len(steps)-1].recordExternalSignalOutcome(event, payload.Index); err != nil {
				return nil, nil, err
			}
		case "ServiceOperationScheduled":
			// Native records the inline (protocol 1.20) shape and never
			// schedules a service call after commit.
			return nil, nil, errors.New("service call history records ServiceOperationScheduled, which Go replay does not read")
		case "ServiceCallCompleted", "ServiceCallFailed", "ServiceCallCancelled":
			if !opensServiceCall(event.Kind, payload.Index, steps) {
				if err := steps[len(steps)-1].recordServiceCallOutcome(ctx, event, options.reader); err != nil {
					return nil, nil, err
				}
				continue
			}
			// An admission that closed the call at once opens and resolves it.
			fallthrough
		case "TimerScheduled", "ActivityScheduled", "ChildWorkflowScheduled", "SideEffectRecorded", "SignalWaitOpened", "ConditionWaitOpened", "VersionMarkerRecorded", "ExternalSignalRequested",
			"ServiceCallStarted", "MemoUpserted", "SearchAttributesUpserted":
			var conditionMember parallelConditionMember
			var selected selectionMember
			if event.Kind == "ConditionWaitOpened" {
				selected, err = payload.parallelGroup.selection(payload.Index, "condition")
				if err == nil && selected.base == 0 {
					conditionMember, err = payload.parallelGroup.condition()
				}
				if err != nil {
					return nil, nil, err
				}
				step, err := newConditionStep(payload)
				if err != nil {
					return nil, nil, err
				}
				if continues, err := continueCondition(steps, &step, selected, conditionMember); err != nil {
					return nil, nil, err
				} else if continues && payload.Index == len(steps)+1 {
					step.openedAt = event.Sequence
					steps = append(steps, step)
					continue
				}
				if conditionMember.base != 0 && !acceptsCondition(steps, conditionMember) {
					return nil, nil, errors.New("condition group members are outside sequential replay order")
				}
			}
			var member parallelBarrierMember
			if event.Kind == "ChildWorkflowScheduled" || event.Kind == "SignalWaitOpened" {
				kind := "signal"
				if event.Kind == "ChildWorkflowScheduled" {
					kind = "child"
				}
				selected, err = payload.parallelGroup.selection(payload.Index, kind)
				if err != nil {
					return nil, nil, err
				}
				if selected.base == 0 && kind == "child" {
					member, err = payload.parallelGroup.barrier(payload.Index, "child")
					if err != nil {
						return nil, nil, err
					}
				}
			}
			if event.Kind == "TimerScheduled" || event.Kind == "ActivityScheduled" {
				kind := "timer"
				if event.Kind == "ActivityScheduled" {
					kind = "activity"
				}
				selected, err = payload.parallelGroup.selection(payload.Index, kind)
				if err != nil {
					return nil, nil, err
				}
				if selected.base == 0 {
					member, err = payload.parallelGroup.barrier(payload.Index, kind)
					if err != nil {
						return nil, nil, err
					}
				}
			}
			closeCancelledWait(steps)
			group, selectionSchedule := nextSelection(steps, selected)
			if payload.Index != len(steps)+1 || !selectionSchedule ||
				(selected.base == 0 && conditionMember.base == 0 && !acceptsNextSchedule(steps, member)) {
				return nil, nil, errors.New("commands are outside sequential replay order")
			}
			step, err := recordedStep(ctx, event, payload, options.reader)
			if err != nil {
				return nil, nil, err
			}
			if step.patch != nil {
				step.numericVersion = hasNumericVersionFields(event.Payload)
			}
			if step.signal != nil {
				step.signal.opened, step.signal.openedSequence = event.Recorded, event.Sequence
			}
			step.openedAt = event.Sequence
			if event.Kind == "ActivityScheduled" || event.Kind == "TimerScheduled" || event.Kind == "ChildWorkflowScheduled" ||
				event.Kind == "SignalWaitOpened" || event.Kind == "ConditionWaitOpened" {
				scoped, err := readScopedEvent(event)
				if err != nil {
					return nil, nil, err
				}
				step.scope = scoped.ScopeID
				if step.scope == "" {
					step.scope = scoped.Activity.ScopeID
				}
				if step.scope == rootScope {
					step.scope = ""
				}
				if step.scope != "" && options.scopeHistory.scope(step.scope) == nil {
					return nil, nil, errors.New("scoped workflow operation names a scope that was not opened")
				}
			}
			step.selection, step.selectionHistory = selected, group
			if selected.kind == "condition" {
				group.condition = len(steps) + 1
			}
			step.parallelBarrier, step.parallelCondition = member, conditionMember
			if !step.resolved.IsZero() {
				step.resolvedAt = event.Sequence
			}
			steps = append(steps, step)
		case "ActivityCancelled", "TimerCancelled":
			groupStop := options.cancellation != nil && event.CommandID == options.cancellation.cause.RequestID &&
				options.cancellation.covers(payload.Index)
			if !groupStop && payload.Index >= 1 && payload.Index <= len(steps) && steps[payload.Index-1].selectionHistory != nil {
				if err := recordSelectionStop(event, payload, steps, i >= closeCleanup); err != nil {
					return nil, nil, err
				}
				continue
			}
			if !groupStop && payload.GroupCancellation.Schema != "" {
				if err := recordGroupSiblingCancellation(event, payload, steps); err != nil {
					return nil, nil, err
				}
				continue
			}
			if event.Kind == "TimerCancelled" && i >= closeCleanup {
				if err := recordBarrierTimerCloseCleanup(event, payload, steps); err != nil {
					return nil, nil, err
				}
				continue
			}
			if event.Kind == "TimerCancelled" {
				return nil, nil, fmt.Errorf("workflow history event %q is unsupported by sequential replay", event.Kind)
			}
			fallthrough
		case "ActivityCancellationAcknowledged":
			if i >= closeCleanup && event.Kind == "ActivityCancelled" {
				if abandoned, err := recordAbandonedCloseCleanup(event, payload, steps); abandoned {
					if err != nil {
						return nil, nil, err
					}
					continue
				}
				if err := recordBarrierCloseCleanup(event, payload, steps); err != nil {
					return nil, nil, err
				}
				continue
			}
			if err := recordActivityStop(event, payload, steps, options.cancellation); err != nil {
				return nil, nil, err
			}
		case "ChildCancellationRequested", "ChildCancellationResolved":
			if err := recordChildCancellation(event, payload.Index, steps, options.cancellation); err != nil {
				return nil, nil, err
			}
		case "TimerFired":
			if payload.Index >= 1 && payload.Index <= len(steps) && steps[payload.Index-1].selectionHistory != nil {
				if err := recordSelectionOutcome(ctx, event, payload, steps, options.reader, "timer"); err != nil {
					return nil, nil, err
				}
				continue
			}
			member, err := payload.parallelGroup.barrier(payload.Index, "timer")
			if err != nil {
				return nil, nil, err
			}
			// An update handler can request a scope's cancellation while
			// the timer runs. The request step follows the timer's.
			if payload.Index < 1 || payload.Index > len(steps) ||
				(member.base == 0 && payload.Index != lastOperation(steps)) || member != steps[payload.Index-1].parallelBarrier ||
				(member.base != 0 && len(steps)-member.base+1 < member.size) {
				return nil, nil, errors.New("timer firing has no matching schedule")
			}
			step := &steps[payload.Index-1]
			if err := step.record(ctx, event, payload, options.reader); err != nil {
				return nil, nil, err
			}
			step.resolvedAt = event.Sequence
		case "ActivityStarted", "ActivityHeartbeatRecorded", "ActivityRetryScheduled", "ActivityCompleted", "ActivityFailed", "ActivityTimedOut":
			if event.Kind == "ActivityCompleted" && payload.ReusedFromRunID != "" {
				// A redrive copies each completed activity before the failed
				// step as one ActivityCompleted, without its schedule.
				step, err := reusedActivityStep(ctx, event, payload, steps, options.reader)
				if err != nil {
					return nil, nil, err
				}
				steps = append(steps, step)
				continue
			}
			if payload.Index < 1 || payload.Index > len(steps) {
				return nil, nil, errors.New("workflow event has no matching schedule")
			}
			step := &steps[payload.Index-1]
			if step.selectionHistory != nil {
				if err := recordSelectionOutcome(ctx, event, payload, steps, options.reader, "activity"); err != nil {
					return nil, nil, err
				}
				continue
			}
			if step.abandonedAfterDelivery() {
				// The workflow went on after the delivery while the
				// abandoned activity kept running.
				if err := step.recordAbandonedActivity(ctx, event, payload, options.reader); err != nil {
					return nil, nil, err
				}
				continue
			}
			member, err := payload.parallelGroup.barrier(payload.Index, "activity")
			if err != nil {
				return nil, nil, err
			}
			group := step.parallelBarrier
			// An update handler can request a scope's cancellation while
			// the activity runs. The request step follows the activity's.
			if group.base == 0 && (payload.Index != lastOperation(steps) || member.base != 0) ||
				group.base != 0 && (len(steps)-group.base+1 < group.size || member.base != 0 && member != group) {
				return nil, nil, errors.New("workflow event has no matching schedule")
			}
			if err := step.record(ctx, event, payload, options.reader); err != nil {
				return nil, nil, err
			}
			if !step.resolved.IsZero() {
				step.resolvedAt = event.Sequence
			}
		case "ChildRunStarted", "ChildRunCompleted", "ChildRunFailed", "ChildRunCancelled", "ChildRunTerminated":
			if payload.Index < 1 || payload.Index > len(steps) {
				return nil, nil, errors.New("child event has no matching schedule")
			}
			if steps[payload.Index-1].selectionHistory != nil {
				if err := recordSelectionOutcome(ctx, event, payload, steps, options.reader, "child"); err != nil {
					return nil, nil, err
				}
				continue
			}
			member, err := payload.parallelGroup.barrier(payload.Index, "child")
			if err != nil {
				return nil, nil, err
			}
			// Native records each grouped child's start right after its
			// schedule, before later members are scheduled. Outcomes follow
			// the whole group. An update handler can request a scope's
			// cancellation while the child runs. The request step follows
			// the child's.
			group := steps[payload.Index-1].parallelBarrier
			scheduled := event.Kind == "ChildRunStarted" || len(steps)-group.base+1 >= group.size
			if group.base == 0 && (payload.Index != lastOperation(steps) || member.base != 0) ||
				group.base != 0 && (!scheduled || member != group) {
				return nil, nil, errors.New("child event has no matching schedule")
			}
			if err := steps[payload.Index-1].recordChild(ctx, event, payload, options.reader); err != nil {
				return nil, nil, err
			}
		default:
			return nil, nil, fmt.Errorf("workflow history event %q is unsupported by sequential replay", event.Kind)
		}
	}
	steps = append(steps, heldRequests...)
	if err := checkSelectionHistory(steps); err != nil {
		return nil, nil, err
	}
	if len(steps) != 0 {
		group := steps[len(steps)-1].parallelBarrier
		if group.base != 0 && group.index != group.size-1 {
			return nil, nil, errors.New("workflow history is missing a scheduled parallel barrier member")
		}
	}
	return steps, log, nil
}

func workflowStartLength(history []historyEvent) (int, error) {
	if len(history) >= 2 && history[0].Kind == "StartAccepted" && history[1].Kind == "WorkflowStarted" {
		return 2, nil
	}
	if len(history) != 0 && history[0].Kind == "WorkflowStarted" {
		var start struct {
			RunID          string `json:"workflow_run_id"`
			Predecessor    string `json:"continued_from_run_id"`
			LinkID         string `json:"workflow_link_id"`
			CallID         string `json:"child_call_id"`
			ParentRunID    string `json:"parent_workflow_run_id"`
			ParentInstance string `json:"parent_workflow_instance_id"`
			ParentSequence int    `json:"parent_sequence"`
		}
		if err := json.Unmarshal(history[0].Payload, &start); err == nil && start.RunID != "" && start.LinkID != "" {
			if start.Predecessor != "" && start.RunID != start.Predecessor {
				return 1, nil
			}
			if start.ParentRunID != "" && start.ParentRunID != start.RunID && start.ParentInstance != "" &&
				start.CallID != "" && start.ParentSequence > 0 {
				return 1, nil
			}
		}
	}
	return 0, errors.New("workflow history requires a canonical start")
}

type redriveStart struct {
	RecoveryKind string    `json:"recovery_kind"`
	RunID        string    `json:"workflow_run_id"`
	Predecessor  string    `json:"continued_from_run_id"`
	Anchor       time.Time `json:"replayed_started_at"`
}

func readRedriveStart(event historyEvent) (*redriveStart, error) {
	if len(event.Payload) == 0 {
		return nil, nil
	}
	var start redriveStart
	if err := json.Unmarshal(event.Payload, &start); err != nil {
		return nil, errors.New("invalid workflow start payload")
	}
	if start.RecoveryKind != "redrive" {
		return nil, nil
	}
	if start.RunID == "" || start.Predecessor == "" || start.Predecessor == start.RunID || start.Anchor.IsZero() {
		return nil, errors.New("redriven workflow is missing its replay start")
	}
	return &start, nil
}

func recordedStep(ctx context.Context, event historyEvent, payload stepEvent, reader replayPayloadReader) (replayStep, error) {
	kind := event.Kind
	if kind == "VersionMarkerRecorded" {
		return recordedPatchMarker(event, &payload.workflowPatchMarker)
	}
	if kind == "ConditionWaitOpened" {
		return newConditionStep(payload)
	}
	if kind == "SignalWaitOpened" {
		if payload.WaitID == "" || payload.SignalName == "" {
			return replayStep{}, errors.New("invalid recorded signal wait")
		}
		return replayStep{id: payload.WaitID, signal: &signalStep{name: payload.SignalName}}, nil
	}
	if kind == "SideEffectRecorded" {
		return recordedSideEffect(ctx, event, payload.Result, reader)
	}
	if kind == "MemoUpserted" || kind == "SearchAttributesUpserted" {
		return recordedMetadata(event, reader.codec.DecodeOptions)
	}
	if kind == "ChildWorkflowScheduled" {
		return recordedChildStep(payload)
	}
	if kind == "ExternalSignalRequested" {
		return recordedExternalSignal(event, reader.codec.DecodeOptions)
	}
	if strings.HasPrefix(kind, "ServiceCall") {
		return recordedServiceCall(ctx, event, reader)
	}
	if kind == "TimerScheduled" {
		if payload.TimerID == "" || payload.Delay <= 0 {
			return replayStep{}, errors.New("invalid timer schedule")
		}
		return replayStep{id: payload.TimerID, delay: payload.Delay, timerFireAt: payload.FireAt}, nil
	}
	if payload.ActivityID == "" || payload.Activity == "" {
		return replayStep{}, errors.New("invalid activity schedule")
	}
	args, err := parseReplayEnvelope(payload.Execution.Arguments)
	if err != nil {
		return replayStep{}, &workflowHistoryDecodeError{event: kind, sequence: event.Sequence, cause: err}
	}
	if args.reference.ID == "" && args.blob == "" {
		return replayStep{}, errors.New("invalid activity schedule")
	}
	protected := reader.codec.Protector != nil
	if protected {
		if err := reader.checkProtectedActivityMode(event, payload); err != nil {
			return replayStep{}, err
		}
	}
	activity := &activityStep{name: payload.Activity, schedule: payload.Execution, inlineArguments: args.blob,
		local: payload.LocalActivity || payload.ExecutionMode == "local"}
	if protected || args.reference.ID != "" {
		if reader.arguments.off() {
			activity.argumentsUnread = true
			return replayStep{id: payload.ActivityID, activity: activity}, nil
		}
		arguments, blob, err := reader.openEnvelope(ctx, payloadcodec.ActivityInput, args)
		if err != nil && ctx.Err() == nil && reader.arguments != nil && reader.arguments.test {
			activity.argumentsUnread = true
			return replayStep{id: payload.ActivityID, activity: activity}, nil
		}
		if err != nil {
			return replayStep{}, &workflowHistoryDecodeError{event: kind, sequence: event.Sequence, cause: err}
		}
		if protected {
			activity.recordedArguments = &arguments
		} else {
			activity.inlineArguments = blob
		}
	}
	return replayStep{id: payload.ActivityID, activity: activity}, nil
}

func (step *replayStep) record(ctx context.Context, event historyEvent, payload stepEvent, reader replayPayloadReader) error {
	kind, recorded := event.Kind, event.Recorded
	if !step.resolved.IsZero() || recorded.IsZero() {
		return errors.New("invalid workflow event time or duplicate resolution")
	}
	if kind == "TimerFired" {
		if step.kind() != "timer" || payload.TimerID != step.id || payload.Delay != step.delay {
			return errors.New("timer firing differs from its schedule")
		}
		step.resolved = recorded
		return nil
	}
	activity := step.activity
	if activity == nil || activity.stop != nil || payload.ActivityID != step.id || payload.Activity != activity.name {
		return errors.New("activity lifecycle event differs from its schedule")
	}
	if reader.codec.Protector != nil {
		if err := reader.checkProtectedActivityMode(event, payload); err != nil {
			return err
		}
	}
	if kind == "ActivityStarted" {
		if activity.attempt != "" || payload.AttemptID == "" || payload.AttemptID == activity.previousAttempt {
			return errors.New("activity started without a new attempt")
		}
		activity.attempt = payload.AttemptID
		activity.started++
		return nil
	}
	// A queue or whole-activity deadline can run out before the next claim.
	// Native can still refer to the attempt that preceded the pending retry.
	pendingTimeout := activity.attempt == "" &&
		(payload.AttemptID == "" || payload.AttemptID == activity.previousAttempt) &&
		(payload.TimeoutKind == "schedule_to_start" || payload.TimeoutKind == "schedule_to_close")
	waitedInQueue := pendingTimeout && (kind == "ActivityTimedOut" ||
		(kind == "ActivityRetryScheduled" && payload.TimeoutKind == "schedule_to_start"))
	currentAttempt := payload.AttemptID != "" && payload.AttemptID == activity.attempt
	if !currentAttempt && !waitedInQueue {
		return errors.New("activity event refers to a different attempt")
	}
	if kind == "ActivityTimedOut" && !validActivityTimeout(payload.TimeoutKind) {
		return errors.New("activity timeout is missing its recorded deadline kind")
	}
	switch kind {
	case "ActivityHeartbeatRecorded":
		// Progress belongs to the current attempt. It neither resolves the
		// activity nor advances the workflow's replay clock.
		return nil
	case "ActivityRetryScheduled":
		if _, err := recordedActivityCauses(event, payload.Exception.Causes); err != nil {
			return err
		}
		if activity.attempt != "" {
			activity.previousAttempt = activity.attempt
			activity.attempt = ""
		}
		return nil
	case "ActivityFailed", "ActivityTimedOut":
		failure, err := recordedActivityFailure(event, payload, reader)
		if err != nil {
			return err
		}
		activity.failure = failure
		step.resolved = recorded
		return nil
	}
	result, err := reader.readEnvelope(ctx, payloadcodec.ActivityResult, payload.Result)
	if err != nil {
		return &workflowHistoryDecodeError{event: kind, sequence: event.Sequence, reason: "payload_type_mismatch", cause: err}
	}
	activity.result = result
	activity.resultSequence = event.Sequence
	step.resolved = recorded
	return nil
}

// checkProtectedActivityMode refuses a recorded local activity, which a
// protected worker never runs. With AllowPlainRead, it can come from before
// protection was turned on.
func (reader replayPayloadReader) checkProtectedActivityMode(event historyEvent, payload stepEvent) error {
	if reader.codec.AllowPlainRead {
		return nil
	}
	if payload.LocalActivity || (payload.ExecutionMode != "" && payload.ExecutionMode != "remote") {
		return &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence,
			cause: &avro.Error{Code: avro.CodePayloadEnvelopeUnsupported, Message: "protected replay requires an ordinary remote activity"}}
	}
	return nil
}

func recordedActivityFailure(event historyEvent, payload stepEvent, reader replayPayloadReader) (*dw.ActivityError, error) {
	failure := &dw.ActivityError{
		ActivityType: payload.Activity, ActivityExecutionID: payload.ActivityID,
		AttemptID: payload.AttemptID, FailureID: payload.FailureID,
	}
	if payload.FailureID == "" {
		return nil, errors.New("activity outcome is missing its recorded failure ID")
	}
	if event.Kind == "ActivityTimedOut" {
		failure.TimeoutKind = dw.TimeoutKind(payload.TimeoutKind)
		failure.TimeoutMessage = payload.Message
		return failure, nil
	}
	cause, err := recordedApplicationFailure(event, payload, "activity", reader)
	if err != nil {
		return nil, err
	}
	failure.Cause = cause
	failure.Causes, err = recordedActivityCauses(event, payload.Exception.Causes)
	if err != nil {
		return nil, err
	}
	return failure, nil
}

func recordedApplicationFailure(event historyEvent, payload stepEvent, operation string, reader replayPayloadReader) (*dw.ApplicationError, error) {
	kind := payload.ExceptionType
	if kind == "" {
		kind = payload.FailureReason
	}
	if kind == "" {
		kind = payload.ExceptionClass
	}
	if kind == "" || payload.Message == "" {
		return nil, errors.New(operation + " failure is missing its recorded classification or message")
	}
	var details any
	if raw := payload.Exception.Details; len(raw) != 0 && !bytes.Equal(raw, []byte("null")) {
		if reader.codec.Protector != nil && !reader.codec.AllowPlainRead {
			return nil, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, cause: unsupportedFailureDetails()}
		}
		var envelope avroEnvelope
		if err := json.Unmarshal(raw, &envelope); err != nil || envelope.Codec != "avro" {
			return nil, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence,
				cause: errors.New(operation + " failure details require an Avro envelope")}
		}
		value, err := reader.codec.DecodeOptions.DecodeBlob(envelope.Blob)
		if err != nil {
			return nil, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, cause: err}
		}
		details = value.Interface()
	}
	return &dw.ApplicationError{
		Type: kind, Message: payload.Message, NonRetryable: payload.NonRetryable, Details: details,
	}, nil
}

// reusedActivityStep reads an activity completion that a redrive copied from
// the failed run. The copy names the activity and its result but not its
// arguments or options, so replay matches it by activity type.
func reusedActivityStep(ctx context.Context, event historyEvent, payload stepEvent, steps []replayStep, reader replayPayloadReader) (replayStep, error) {
	if payload.Index != len(steps)+1 || !acceptsNextSchedule(steps, parallelBarrierMember{}) ||
		payload.ActivityID == "" || payload.Activity == "" || payload.parallelGroup.Path != nil ||
		payload.parallelGroup.parallelGroupFrame != (parallelGroupFrame{}) {
		return replayStep{}, errors.New("reused activity is outside sequential replay order")
	}
	if reader.codec.Protector != nil {
		if err := reader.checkProtectedActivityMode(event, payload); err != nil {
			return replayStep{}, err
		}
	}
	result, err := reader.readEnvelope(ctx, payloadcodec.ActivityResult, payload.Result)
	if err != nil {
		return replayStep{}, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, reason: "payload_type_mismatch", cause: err}
	}
	return replayStep{
		id: payload.ActivityID, historySeq: event.Sequence, openedAt: event.Sequence, resolvedAt: event.Sequence,
		resolved: event.Recorded,
		activity: &activityStep{name: payload.Activity, reused: true, result: result, resultSequence: event.Sequence},
	}, nil
}

// scheduleOrigin reads the fire that started the run from its first
// ScheduleTriggered event, as the Python and Rust SDKs do. A malformed
// event names no origin.
func scheduleOrigin(history []historyEvent) (workflowcontext.ScheduleOrigin, bool) {
	for _, event := range history {
		if event.Kind != "ScheduleTriggered" {
			continue
		}
		var fire struct {
			ScheduleID     string          `json:"schedule_id"`
			OccurrenceTime string          `json:"occurrence_time"`
			TriggerNumber  json.RawMessage `json:"trigger_number"`
		}
		if json.Unmarshal(event.Payload, &fire) != nil || fire.ScheduleID == "" {
			return workflowcontext.ScheduleOrigin{}, false
		}
		origin := workflowcontext.ScheduleOrigin{ScheduleID: fire.ScheduleID}
		if occurrence, err := time.Parse(time.RFC3339Nano, fire.OccurrenceTime); err == nil {
			origin.OccurrenceTime = occurrence
		}
		if number, err := strconv.ParseInt(string(fire.TriggerNumber), 10, 64); err == nil && number > 0 {
			origin.TriggerNumber = number
		}
		return origin, true
	}
	return workflowcontext.ScheduleOrigin{}, false
}
