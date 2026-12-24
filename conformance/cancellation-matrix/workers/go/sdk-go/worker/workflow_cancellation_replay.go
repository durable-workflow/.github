package worker

import (
	"encoding/json"
	"errors"
	"reflect"
	"slices"
	"time"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/workflow"
)

const (
	cancellationContextSchema  = "durable-workflow.cancellation-context/v1"
	cancellationRequestedEvent = "CooperativeCancellationRequested"
	cancellationDeliveredEvent = "CooperativeCancellationDelivered"
)

type cancellationBoundary struct {
	Operation int    `json:"sequence"`
	Kind      string `json:"call_kind"`
	// Span is the size of a parallel group boundary. It is zero for a
	// single operation, which the wire spells as an omitted span or 1.
	Span int `json:"sequence_span,omitempty"`
}

func (boundary cancellationBoundary) supported() bool {
	switch boundary.Kind {
	case "timer", "signal", "activity", localActivityKind, "condition", "child", serviceOperationKind:
		return boundary.Operation > 0 && boundary.Span == 0
	case "parallel":
		return boundary.Operation > 0 && boundary.Span >= 1 && boundary.Span <= parallelBatchLimit
	default:
		return false
	}
}

// withSpan reads the recorded or acknowledged span of a boundary. A single
// operation has none or 1. A parallel group names its size, which history
// omits when it is 1.
func (boundary cancellationBoundary) withSpan(span *int) (cancellationBoundary, bool) {
	if boundary.Kind == "parallel" {
		boundary.Span = 1
		if span != nil {
			boundary.Span = *span
		}
		return boundary, boundary.supported()
	}
	boundary.Span = 0
	return boundary, (span == nil || *span == 1) && boundary.supported()
}

// covers reports whether a delivered parallel boundary spans sequence.
func (boundary cancellationBoundary) covers(sequence int) bool {
	return boundary.Kind == "parallel" && sequence >= boundary.Operation && sequence < boundary.Operation+boundary.Span
}

type cancellationReplay struct {
	cause             *workflow.CancellationError
	rootID            string
	request           int
	requestAcceptedAt time.Time
	delivery          int
	cancellationBoundary
	at           time.Time
	deliveryID   string
	deliveryTask cancellationTask
	outcome      string // of the cleanup, in an export of a closed run
	// scopeRefused is the sequence at which the Server refused this claim a
	// new scope because of the request.
	scopeRefused int
}

type cancellationTask struct {
	ID         string `json:"id"`
	Attempt    int    `json:"attempt_count"`
	LeaseOwner string `json:"lease_owner"`
}

type cancellationHistoryEvent struct {
	RunID     string          `json:"workflow_run_id"`
	CommandID string          `json:"workflow_command_id"`
	Context   json.RawMessage `json:"cancellation"`
	Command   *struct {
		ID         string    `json:"id"`
		Kind       string    `json:"type"`
		RunID      string    `json:"resolved_run_id"`
		AcceptedAt time.Time `json:"accepted_at"`
	} `json:"command"`
	Task cancellationTask `json:"task"`
	cancellationBoundary
	Span       *int `json:"sequence_span"`
	Member     *int `json:"operation_sequence"`
	MemberSpan *int `json:"operation_sequence_span"`
	Cleanup    struct {
		ID         string    `json:"request_id"`
		Outcome    string    `json:"outcome"`
		Delivery   string    `json:"delivery_history_event_id"`
		Operation  int       `json:"delivery_sequence"`
		Deadline   time.Time `json:"cleanup_deadline_at"`
		FinishedAt time.Time `json:"finished_at"`
	} `json:"cancellation_cleanup"`
}

func readCancellationReplay(bundle *exportedHistoryBundle, history []historyEvent, terminal historyEvent) (*cancellationReplay, error) {
	if output := bundle.Payloads.Output; output.Available || output.Codec != "" ||
		(len(output.Data) != 0 && string(output.Data) != "null") {
		return nil, errors.New("cancelled workflow export has an unexpected output")
	}
	closed, err := decodeCancellationEvent(terminal, bundle.Workflow.RunID)
	if err != nil {
		return nil, err
	}
	if stopped, found := closed.closedByServer(); found {
		return nil, stopped
	}
	cancel, err := readCancellationHistory(history, bundle.Workflow.RunID)
	if err != nil {
		return nil, err
	}
	if cancel == nil {
		return nil, errors.New("cancelled workflow history is missing its recorded delivery")
	}
	cleanup := closed.Cleanup
	cause := cancel.cause
	cancel.outcome = cleanup.Outcome
	delivery, deliveryID, operation, at := cancel.delivery, cancel.deliveryID, cancel.Operation, cancel.at
	if delivery == 0 {
		delivery, deliveryID, operation, at = deliveryInScope(history, cause.RequestID)
	}
	if delivery == 0 || terminal.Sequence <= delivery || terminal.Recorded.Before(at) {
		return nil, errors.New("cancelled workflow history is missing its recorded delivery")
	}
	if cleanup.Outcome == "" || closed.CommandID != cause.RequestID || cleanup.ID != cause.RequestID ||
		cleanup.Delivery != deliveryID || cleanup.Operation != operation ||
		!cleanup.Deadline.Equal(cause.CleanupDeadline) || cleanup.FinishedAt.Before(at) ||
		!cleanup.FinishedAt.Before(cause.CleanupDeadline) || terminal.Recorded.Before(cleanup.FinishedAt) {
		return nil, errors.New("workflow cancellation outcome does not confirm the recorded delivery")
	}
	return cancel, nil
}

// deliveryInScope finds where a workflow that waited in a scope got the run's
// cancellation: the sequence, ID, operation and time of that event.
func deliveryInScope(history []historyEvent, requestID string) (int, string, int, time.Time) {
	for _, event := range history {
		if event.Kind != scopeDeliveredEvent {
			continue
		}
		var payload scopeEventPayload
		var context scopedContext
		if json.Unmarshal(event.Payload, &payload) != nil || json.Unmarshal(payload.Cancellation, &context) != nil {
			continue // readScopeHistory refuses it.
		}
		for _, entry := range context.Lineage {
			if entry.ScopeID == rootScope && entry.RequestID == requestID {
				return event.Sequence, event.ID, payload.Sequence, event.Recorded
			}
		}
	}
	return 0, "", 0, time.Time{}
}

// cleanupFailed is the outcome of a cleanup that returned an error.
const cleanupFailed = "failed"

// cancelledByServer says that the Server closed a cancelled run, for example
// when the time for the cleanup was over, so there is no workflow outcome to
// compare. An outcome that this SDK doesn't know is treated in the same way.
type cancelledByServer struct{ at time.Time }

// closedByServer reports whether event, a WorkflowCancelled, is such a close.
func (event cancellationHistoryEvent) closedByServer() (cancelledByServer, bool) {
	outcome := event.Cleanup.Outcome
	return cancelledByServer{event.Cleanup.FinishedAt}, outcome != "" && outcome != "completed" && outcome != cleanupFailed
}

func (cancelledByServer) Error() string { return "workflow cancelled without a workflow outcome" }

// before drops the stops of the run's open work, which the Server recorded
// when it closed the run.
func (closed cancelledByServer) before(history []historyEvent) []historyEvent {
	end := len(history)
	for end > 0 && !closed.at.IsZero() && !history[end-1].Recorded.Before(closed.at) &&
		(history[end-1].Kind == "TimerCancelled" || history[end-1].Kind == "ActivityCancelled") {
		end--
	}
	return history[:end]
}

func readCancellationHistory(history []historyEvent, runID string) (*cancellationReplay, error) {
	var cancel *cancellationReplay
	var requestContext any
	var requestRecorded time.Time
	var cleanupStarted *historyEvent
	for _, event := range history {
		switch event.Kind {
		case timeoutCleanupStartedEvent:
			if cleanupStarted != nil || cancel != nil {
				return nil, errors.New("workflow history has an unordered or repeated timeout cleanup")
			}
			cleanupStarted = &event
		case cancellationRequestedEvent:
			if cancel != nil {
				return nil, errors.New("workflow history repeats its cancellation request")
			}
			payload, err := decodeCancellationEvent(event, runID)
			if err != nil {
				return nil, err
			}
			cancel, err = readCancellationRequest(payload, event)
			if err != nil {
				return nil, err
			}
			requestContext, err = decodeHistoryJSON(payload.Context)
			if err != nil {
				return nil, err
			}
			requestRecorded = event.Recorded
		case cancellationDeliveredEvent:
			if cancel == nil || cancel.delivery != 0 || event.Sequence <= cancel.request {
				return nil, errors.New("workflow history has an unordered or duplicate cancellation delivery")
			}
			payload, err := decodeCancellationEvent(event, runID)
			if err != nil {
				return nil, err
			}
			context, err := decodeHistoryJSON(payload.Context)
			if err != nil || payload.CommandID != cancel.cause.RequestID || !reflect.DeepEqual(requestContext, context) {
				return nil, errors.New("workflow cancellation context changed at delivery")
			}
			boundary, supported := payload.cancellationBoundary.withSpan(payload.Span)
			if !supported || payload.Member != nil || (payload.MemberSpan != nil && *payload.MemberSpan != 1) {
				return nil, errors.New("workflow cancellation has an unsupported operation boundary")
			}
			if event.Recorded.Before(requestRecorded) || !event.Recorded.Before(cancel.cause.CleanupDeadline) {
				return nil, errors.New("workflow cancellation delivery is outside its recorded budget")
			}
			cancel.delivery, cancel.deliveryID, cancel.at = event.Sequence, event.ID, event.Recorded
			cancel.cancellationBoundary = boundary
			cancel.deliveryTask = payload.Task
		}
	}
	if err := checkTimeoutCleanupStart(cleanupStarted, cancel); err != nil {
		return nil, err
	}
	return cancel, nil
}

func decodeCancellationEvent(event historyEvent, runID string) (cancellationHistoryEvent, error) {
	var payload cancellationHistoryEvent
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return payload, err
	}
	if err := json.Unmarshal(event.Payload, &payload); err != nil {
		return payload, errors.New("invalid recorded workflow cancellation")
	}
	if runID == "" || payload.RunID != runID || payload.CommandID == "" || payload.CommandID != event.CommandID ||
		event.ID == "" || event.Sequence < 1 || event.Recorded.IsZero() {
		return payload, errors.New("workflow cancellation event does not match its run or command")
	}
	return payload, nil
}

func readCancellationRequest(payload cancellationHistoryEvent, event historyEvent) (*cancellationReplay, error) {
	var context struct {
		Schema      string    `json:"schema"`
		ID          string    `json:"request_id"`
		RootID      string    `json:"root_request_id"`
		ParentID    string    `json:"parent_request_id"`
		Reason      string    `json:"reason"`
		RequestedAt time.Time `json:"requested_at"`
		Deadline    time.Time `json:"cleanup_deadline_at"`
		Cause       *string   `json:"cause"`
	}
	if err := json.Unmarshal(payload.Context, &context); err != nil ||
		context.Schema != cancellationContextSchema || context.ID == "" || context.ID != payload.CommandID ||
		context.RequestedAt.IsZero() || event.Recorded.Before(context.RequestedAt) || !context.Deadline.After(context.RequestedAt) {
		return nil, errors.New("workflow cancellation has an invalid recorded context")
	}
	acceptedAt := context.RequestedAt
	if context.ParentID != "" {
		if context.RootID == "" || context.RootID == context.ID || context.ParentID == context.ID {
			return nil, errors.New("workflow cancellation has an invalid parent request")
		}
		// A descendant inherits the root context's clock. Its live claim
		// instead reports the acceptance time of its own recorded command.
		acceptedAt = time.Time{}
		if command := payload.Command; command != nil {
			if command.ID != context.ID || command.Kind != "request_cancellation" || command.RunID != payload.RunID ||
				command.AcceptedAt.Before(context.RequestedAt) || command.AcceptedAt.After(event.Recorded) {
				return nil, errors.New("workflow cancellation has an invalid descendant command")
			}
			acceptedAt = command.AcceptedAt
		}
	}
	// Only the run's own root request can be timeout cleanup; the cause is
	// never inherited by a descendant.
	cause := &workflow.CancellationError{
		RequestID: context.ID, Reason: context.Reason,
		RequestedAt: context.RequestedAt, CleanupDeadline: context.Deadline,
		Cause: workflow.CancellationRequested,
	}
	switch {
	case context.Cause == nil || *context.Cause == string(workflow.CancellationRequested):
	case *context.Cause == string(workflow.CancellationTimeout) && context.ParentID == "" &&
		(context.RootID == "" || context.RootID == context.ID):
		cause.Cause = workflow.CancellationTimeout
	default:
		return nil, errors.New("workflow cancellation has an unsupported recorded cause")
	}
	return &cancellationReplay{cause: cause, rootID: context.RootID, request: event.Sequence, requestAcceptedAt: acceptedAt}, nil
}

func (cancel *cancellationReplay) bind(steps []replayStep, timerCancelled bool, groupTimers map[int]bool) ([]replayStep, error) {
	if cancel.Kind == "parallel" {
		return cancel.bindGroup(steps, groupTimers)
	}
	if len(groupTimers) != 0 {
		return nil, errors.New("workflow cancellation cancelled a timer outside its recorded boundary")
	}
	if len(steps)+1 == cancel.Operation && !timerCancelled {
		if len(steps) != 0 && !settledBeforeNext(steps) {
			return nil, errors.New("workflow cancellation skipped an earlier pending operation")
		}
		return append(steps, replayStep{
			cancellation: cancel, cancelledBeforeSchedule: true,
			openedAt: cancel.delivery, resolvedAt: cancel.delivery, resolved: cancel.at,
		}), nil
	}
	if len(steps) != cancel.Operation {
		return nil, errors.New("workflow cancellation does not follow the recorded command order")
	}
	step := &steps[len(steps)-1]
	if step.cancellationKind() != cancel.Kind || (step.resolvedAt != 0 && step.resolvedAt < cancel.request) {
		return nil, errors.New("workflow cancellation delivery does not match its pending operation")
	}
	if cancel.Kind == "timer" && !timerCancelled && step.resolvedAt == 0 {
		return nil, errors.New("workflow cancellation did not settle its recorded timer")
	}
	if wait := step.condition; wait != nil && wait.Timeout != nil && wait.timerID != "" && !timerCancelled && !wait.fired && !wait.timerCancelled {
		return nil, errors.New("workflow cancellation did not settle its recorded condition timeout")
	}
	if step.activity != nil {
		if err := step.validateActivityStop(); err != nil {
			return nil, err
		}
	}
	if step.child != nil {
		if err := step.validateChildCancellation(); err != nil {
			return nil, err
		}
	}
	step.cancellation = cancel
	return steps, nil
}

// bindGroup binds a delivery at a parallel group or activity/timer
// selection. Native cancels each open member under the request before it
// records the delivery, and the group's wait returns the cancellation.
func (cancel *cancellationReplay) bindGroup(steps []replayStep, groupTimers map[int]bool) ([]replayStep, error) {
	if len(steps)+1 == cancel.Operation {
		if len(groupTimers) != 0 || (len(steps) != 0 && !settledBeforeNext(steps)) {
			return nil, errors.New("workflow cancellation skipped an earlier pending operation")
		}
		return append(steps, replayStep{
			cancellation: cancel, cancelledBeforeSchedule: true,
			openedAt: cancel.delivery, resolvedAt: cancel.delivery, resolved: cancel.at,
		}), nil
	}
	first := cancel.Operation - 1
	if first >= len(steps) || first+groupSpan(steps, first, cancel.Span) != len(steps) {
		return nil, errors.New("workflow cancellation does not follow the recorded command order")
	}
	members := steps[first:]
	group := members[0].selectionHistory
	allResolved := true
	for index := range members {
		step := &members[index]
		member := step.parallelBarrier
		inGroup := member.base == cancel.Operation && member.size == cancel.Span && member.index == index
		if group != nil {
			inGroup = step.selectionHistory == group && step.selection.base == cancel.Operation && step.selection.size == cancel.Span
		} else if condition := step.parallelCondition; condition.base != 0 {
			inGroup = condition.base == cancel.Operation && condition.size == cancel.Span
		}
		if !inGroup || step.cancellation != nil {
			return nil, errors.New("workflow cancellation delivery does not match its pending group")
		}
		before := step.resolvedAt != 0 && step.resolvedAt < cancel.request
		// A wait that Server 3.76.0 opened again goes on in a later step.
		allResolved = allResolved && (before || step.condition != nil && step.condition.next != 0)
		if before && step.activity != nil && step.activity.failure != nil {
			return nil, errors.New("workflow cancellation was delivered to a group that had already failed")
		}
		switch {
		case step.resolvedAt != 0:
			if groupTimers[cancel.Operation+index] {
				return nil, errors.New("workflow cancellation cancelled a timer that had fired")
			}
		case step.activity != nil:
			if err := step.validateActivityStop(); err != nil {
				return nil, err
			}
		case step.child != nil:
			if err := step.validateChildCancellation(); err != nil {
				return nil, err
			}
		case step.condition != nil || step.signal != nil:
		case !groupTimers[cancel.Operation+index]:
			return nil, errors.New("workflow cancellation did not settle its recorded group timer")
		}
	}
	if allResolved || (group != nil && group.resolvedAt != 0 && group.resolvedAt < cancel.request) {
		return nil, errors.New("workflow cancellation was delivered to a group that resolved before the request")
	}
	for index := range members {
		members[index].cancellation = cancel
	}
	return steps, nil
}

// groupSpan is the number of steps of the group that starts at the index
// first, with the waits that Server 3.76.0 opened again.
func groupSpan(steps []replayStep, first, size int) int {
	switch {
	case steps[first].selectionHistory != nil && first+size <= len(steps):
		return selectionSpan(steps, first)
	case steps[first].parallelCondition.base != 0:
		return conditionGroupEnd(steps, first) - first
	}
	return size
}

// settledBeforeNext reports whether the last recorded operation finished
// before the one that a cancellation delivery stopped before it scheduled. A
// race has finished once it's decided, also if its loser is still open.
func settledBeforeNext(steps []replayStep) bool {
	return acceptsNextSchedule(steps, parallelBarrierMember{})
}

// checkGroupTimer validates a timer member that Native cancelled under the
// request while delivering at its parallel group or selection.
func (cancel *cancellationReplay) checkGroupTimer(event historyEvent, payload stepEvent, steps []replayStep, cancelled map[int]bool) error {
	first := cancel.Operation - 1
	if event.Sequence <= cancel.request || cancel.delivery == 0 || event.Sequence >= cancel.delivery ||
		event.CommandID != cancel.cause.RequestID || !cancel.covers(payload.Index) ||
		first >= len(steps) || len(steps) != first+groupSpan(steps, first, cancel.Span) || cancelled[payload.Index] ||
		event.Recorded.IsZero() || event.Recorded.After(cancel.at) {
		return errors.New("group timer cancellation is outside its recorded delivery boundary")
	}
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return err
	}
	step := steps[payload.Index-1]
	if step.kind() != "timer" || step.id != payload.TimerID || step.delay != payload.Delay ||
		step.timerFireAt.IsZero() || !step.timerFireAt.Equal(payload.FireAt) || step.resolvedAt != 0 {
		return errors.New("group timer cancellation differs from its recorded schedule")
	}
	return nil
}

func (cancel *cancellationReplay) checkTimer(event historyEvent, payload stepEvent, steps []replayStep) error {
	if event.Sequence <= cancel.request || event.Sequence >= cancel.delivery ||
		event.CommandID != cancel.cause.RequestID || payload.Index != cancel.Operation || len(steps) != cancel.Operation ||
		event.Recorded.IsZero() || event.Recorded.After(cancel.at) {
		return errors.New("timer cancellation is outside its recorded delivery boundary")
	}
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return err
	}
	step := &steps[len(steps)-1]
	if cancel.Kind == "condition" && payload.TimerKind == "condition_timeout" {
		if step.condition == nil || step.id != payload.ConditionID || step.condition.timerID != payload.TimerID || step.resolvedAt != 0 {
			return errors.New("workflow timer cancellation differs from its recorded condition timeout")
		}
		return nil
	}
	if cancel.Kind != "timer" || payload.TimerKind != "" || step.kind() != "timer" || step.id != payload.TimerID || step.delay != payload.Delay ||
		step.timerFireAt.IsZero() || !step.timerFireAt.Equal(payload.FireAt) || step.resolvedAt != 0 {
		return errors.New("timer cancellation differs from its recorded schedule")
	}
	return nil
}

func (step replayStep) cancellationKind() string {
	if step.child != nil {
		return "child"
	}
	if step.service != nil {
		return serviceOperationKind
	}
	if step.condition != nil {
		return "condition"
	}
	if step.activity != nil && step.activity.local {
		return localActivityKind
	}
	return step.kind()
}

func (r *workflowReplay) cancellationBeforeSchedule(kind string, source workflowcontext.Source) error {
	if r.cursor == len(r.steps) {
		return r.requestCancellation(kind)
	}
	step := r.steps[r.cursor]
	if !step.cancelledBeforeSchedule {
		return nil
	}
	if step.kind() != kind {
		return r.wrongCommand(kind, step.kind(), source)
	}
	return r.replayCancellation(step.cancellation)
}

func (r *workflowReplay) cancellationAtWait(step replayStep) error {
	if step.cancellation != nil {
		return r.replayCancellation(step.cancellation)
	}
	if r.observedRequest != 0 && r.cursor == len(r.steps)-1 && step.resolvedAt != 0 && !step.passed(r.observedRequest) {
		// The operation ended after the request, so the workflow gets the
		// cancellation there and not the outcome.
		return r.yield(nil)
	}
	if r.cancellation != nil && !step.passed(r.cancellation.request) && !r.wentOn() {
		return r.requestCancellation(step.cancellationKind())
	}
	return nil
}

// passed reports whether the workflow has left the step, for a cancellation
// that was requested at the given place in history. That's so when the step
// ended before. A condition and a local activity end in the workflow's own
// task, which goes on from there, also when the request arrives during that
// task.
func (step replayStep) passed(request int) bool {
	if step.resolvedAt == 0 || step.resolvedAt < request {
		return step.resolvedAt != 0
	}
	if step.activity != nil {
		return step.activity.local && (step.activity.resultSequence != 0 || step.activity.failure != nil)
	}
	return step.condition != nil && !step.condition.fired && step.waitStop == nil
}

// wentOn reports whether a later step is recorded, so that the workflow has
// left the one at the cursor. A Server before 3.77.0 applied a signal at the
// end of a task, and so could record it after a request that the workflow had
// yet to see. A scope's cancel request doesn't count: an update handler can
// record it while the workflow waits.
func (r *workflowReplay) wentOn() bool {
	return slices.ContainsFunc(r.steps[r.cursor+1:], func(step replayStep) bool { return step.scopeStep == nil || !step.scopeStep.request })
}

func (r *workflowReplay) requestCancellation(kind string) error {
	if r.cancellation == nil || r.cancellation.delivery != 0 {
		return nil
	}
	if err := r.runMessages(len(r.steps)-r.cursor, 0); err != nil {
		return err
	}
	// A newly authored prefix must commit before the Server can acknowledge
	// a cancellation at a later operation. The next claim can replay it.
	if len(r.prefix) == 0 {
		r.cancellationIntent = &cancellationBoundary{Operation: r.nextSequence(), Kind: kind}
	}
	return r.yield(nil)
}

// requestGroupCancellation asks the Server to deliver a pending
// cancellation at a parallel group or selection that starts at base.
func (r *workflowReplay) requestGroupCancellation(base, span int) error {
	if r.cancellation == nil || r.cancellation.delivery != 0 {
		return nil
	}
	if err := r.runMessages(len(r.steps)-r.cursor, 0); err != nil {
		return err
	}
	if len(r.prefix) == 0 {
		r.cancellationIntent = &cancellationBoundary{Operation: base, Kind: "parallel", Span: span}
	}
	return r.yield(nil)
}

// cancelBeforeWaits asks for a pending cancellation at a race or group with a
// condition, a signal or a child that hasn't started. One that ended before
// the request is replayed. The Server can't deliver at one that is open.
func (r *workflowReplay) cancelBeforeWaits(base, span int) error {
	if r.cancellation == nil || r.cancellation.delivery != 0 {
		return nil
	}
	if r.cursor == len(r.steps) {
		return r.requestGroupCancellation(base, span)
	}
	if r.steps[r.cursor].cancellation != nil || r.leftBeforeRequest() {
		return nil
	}
	r.fault = errors.New("the Server can't cancel a run while it waits in Select or Parallel for a condition, a signal or a child")
	return r.fault
}

// leftBeforeRequest reports whether the race or the group of conditions at
// the cursor ended before the run's cancellation was requested.
func (r *workflowReplay) leftBeforeRequest() bool {
	first := r.steps[r.cursor]
	before := func(sequence int) bool { return sequence != 0 && sequence < r.cancellation.request }
	if history := first.selectionHistory; history != nil {
		return before(history.resolvedAt)
	}
	for _, step := range r.steps[r.cursor:] {
		if group := step.parallelCondition; group.base != 0 && group.base == first.parallelCondition.base && !before(step.resolvedAt) {
			return false
		}
	}
	return true
}

// groupCancellation replays a delivery recorded at the group that starts at
// base, or reports that none was recorded there.
func (r *workflowReplay) groupCancellation(base, span int, source workflowcontext.Source) (bool, error) {
	if r.cursor >= len(r.steps) {
		return false, nil
	}
	cancel := r.steps[r.cursor].cancellation
	if cancel == nil {
		return false, nil
	}
	if cancel.Kind != "parallel" || cancel.Operation != base || cancel.Span != span {
		mismatch := shapeMismatch(base, "cancelled group", "different cancellation boundary",
			"recorded_command_mismatch", "workflow changed the group its cancellation was delivered to", source)
		r.fault = mismatch
		return true, mismatch
	}
	steps := 1
	if !r.steps[r.cursor].cancelledBeforeSchedule {
		steps = groupSpan(r.steps, r.cursor, span)
	}
	if err := r.advanceBy(steps, cancel.at); err != nil {
		return true, err
	}
	r.cancellationApplied = true
	return true, cancel.cause
}

func (r *workflowReplay) replayCancellation(cancel *cancellationReplay) error {
	if err := r.advance(cancel.at); err != nil {
		return err
	}
	r.cancellationApplied = true
	return cancel.cause
}

func matchCancelledReplay(replayed replayResult, cancelled *cancellationReplay, sequence int, source workflowcontext.Source) error {
	if replayed.err != nil {
		clean := onlyCancelled(replayed.err)
		if cancelled.outcome != cleanupFailed {
			// Server 3.76.0 records an error that joins the cancellation as completed.
			clean = clean || errors.Is(replayed.err, cancelled.cause)
		}
		if !replayed.workflowReturnedError || !clean && cancelled.outcome != cleanupFailed {
			return replayed.err
		}
		if !clean || cancelled.outcome != cleanupFailed {
			return nil
		}
	}
	if cancelled.outcome == cleanupFailed {
		return shapeMismatch(sequence, "workflow cancellation cleanup", "different workflow outcome",
			"recorded_command_mismatch", "workflow finished the cleanup that its history records as failed", source)
	}
	// The Server closes a cancelled run that continues as new as cancelled.
	if replayed.command == nil || (replayed.command.Type != "complete_workflow" && replayed.command.Type != "continue_as_new") {
		return shapeMismatch(sequence, "workflow cancellation cleanup", "different workflow outcome",
			"recorded_command_mismatch", "workflow did not finish its recorded cancellation cleanup", source)
	}
	return nil
}

// onlyCancelled reports whether err is the cancellation of the run or of a
// scope, also when it's wrapped. An error that joins it with another one, such
// as a refund that failed, is a failed cleanup, and so is a saga whose
// compensation failed.
func onlyCancelled(err error) bool {
	for err != nil {
		if _, found := err.(*workflow.CancellationError); found {
			return true
		}
		if _, found := err.(*workflow.SagaCompensationError); found {
			return false
		}
		if joined, found := err.(interface{ Unwrap() []error }); found {
			for _, member := range joined.Unwrap() {
				if !onlyCancelled(member) {
					return false
				}
			}
			return len(joined.Unwrap()) != 0
		}
		err = errors.Unwrap(err)
	}
	return false
}
