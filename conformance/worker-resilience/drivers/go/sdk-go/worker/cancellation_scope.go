package worker

import (
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"time"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/workflow"
)

// The Server's cancellation scope execution (Server #1800).
const (
	scopeRequestCommand      = "request_scope_cancellation"
	scopeOpenedEvent         = "CancellationScopeOpened"
	scopeRequestStepEvent    = "ScopeCancellationRequested"
	scopeRequestedEvent      = "CancellationScopeRequested"
	scopeConflictEvent       = "CancellationScopeRequestConflicted"
	scopePreparedEvent       = "CancellationScopeDeliveryPrepared"
	scopeDeliveredEvent      = "CancellationScopeDelivered"
	scopeSchema              = "durable-workflow.cancellation-scope/v1"
	scopeRequestSchema       = "durable-workflow.cancellation-scope-request/v1"
	scopeRequestStepSchema   = "durable-workflow.scope-cancellation-request/v1"
	scopedContextSchema      = "durable-workflow.scoped-cancellation-context/v1"
	scopePreparationSchema   = "durable-workflow.cancellation-scope-preparation/v5"
	scopeDeliverySchema      = "durable-workflow.cancellation-scope-delivery/v1"
	scopedActivityStopSchema = "durable-workflow.activity-scope-cancellation/v1"
	scopedTimerStopSchema    = "durable-workflow.scoped-timer-cancellation/v1"
	scopedChildStopSchema    = "durable-workflow.scoped-child-cancellation/v1"
	rootScope                = workflowcontext.RootScope
)

// scopeMemberKinds are the operations that a cancellation scope can hold.
var scopeMemberKinds = []string{"activity", "timer", "child_workflow", localActivityKind, signalWaitMember, conditionWaitMember}

func scopeRefusal(reason, message string) error {
	return &workflow.CancellationScopeError{Reason: reason, Message: message}
}

// scopeRecord is one scope of a run, read from its history.
type scopeRecord struct {
	id        string
	parent    string
	shielded  bool
	sequence  int
	request   *scopeRequestRecord
	prepared  *scopeBoundaryRecord
	delivered *scopeBoundaryRecord
	// coveredBy is the ancestor whose preparation froze this scope.
	coveredBy *scopeRecord
}

type scopeRequestRecord struct {
	id    string
	event int
	cause workflow.CancellationError
}

type scopeBoundaryRecord struct {
	cancellationBoundary
	requestID   string
	event       int
	eventID     string
	at          time.Time
	descendants []string
}

// scopeHistory is the scope tree of one run, with its requests,
// preparations and deliveries.
type scopeHistory struct {
	runID string
	byID  map[string]*scopeRecord
}

func (history *scopeHistory) scope(id string) *scopeRecord {
	if history == nil {
		return nil
	}
	return history.byID[id]
}

type scopeEventPayload struct {
	Schema       string          `json:"schema"`
	RunID        string          `json:"workflow_run_id"`
	Sequence     int             `json:"sequence"`
	ScopeID      string          `json:"scope_id"`
	Parent       *string         `json:"parent_scope_id"`
	Shield       *bool           `json:"shield_parent"`
	RequestID    string          `json:"request_id"`
	Outcome      string          `json:"request_outcome"`
	Cancellation json.RawMessage `json:"cancellation"`
	CallKind     string          `json:"call_kind"`
	Span         *int            `json:"sequence_span"`
	Operation    *int            `json:"operation_sequence"`
	OperationRun *int            `json:"operation_sequence_span"`
	Descendants  []struct {
		ScopeID string          `json:"scope_id"`
		Waits   json.RawMessage `json:"wait_members"`
	} `json:"descendant_members"`
	Waits       json.RawMessage `json:"wait_members"`
	Preparation string          `json:"preparation_history_event_id"`
}

type scopedContext struct {
	Schema string `json:"schema"`
	Root   struct {
		Schema      string    `json:"schema"`
		RequestID   string    `json:"request_id"`
		Reason      string    `json:"reason"`
		RequestedAt time.Time `json:"requested_at"`
		Deadline    time.Time `json:"cleanup_deadline_at"`
	} `json:"root_context"`
	Lineage []struct {
		ScopeID   string    `json:"scope_id"`
		RequestID string    `json:"request_id"`
		Deadline  time.Time `json:"cleanup_deadline_at"`
	} `json:"lineage"`
}

func invalidScopeHistory(detail string) error {
	return fmt.Errorf("invalid cancellation scope history: %s", detail)
}

// readScopeHistory reads the run's scope tree before step projection.
func readScopeHistory(history []historyEvent, runID string) (*scopeHistory, error) {
	var scopes *scopeHistory
	for _, event := range history {
		switch event.Kind {
		case scopeOpenedEvent, scopeRequestStepEvent, scopeRequestedEvent, scopeConflictEvent, scopePreparedEvent, scopeDeliveredEvent:
		default:
			continue
		}
		if _, err := decodeHistoryJSON(event.Payload); err != nil {
			return nil, err
		}
		var payload scopeEventPayload
		if err := json.Unmarshal(event.Payload, &payload); err != nil {
			return nil, invalidScopeHistory("undecodable " + event.Kind)
		}
		if scopes == nil {
			scopes = &scopeHistory{runID: payload.RunID, byID: make(map[string]*scopeRecord)}
			if runID != "" && payload.RunID != runID {
				return nil, invalidScopeHistory("a scope event names another run")
			}
		}
		if payload.RunID == "" || payload.RunID != scopes.runID {
			return nil, invalidScopeHistory("a scope event names another run")
		}
		if event.Kind == scopeOpenedEvent {
			if err := scopes.open(payload); err != nil {
				return nil, err
			}
			continue
		}
		scope := scopes.byID[payload.ScopeID]
		if scope == nil {
			return nil, invalidScopeHistory(event.Kind + " names a scope that was not opened")
		}
		switch event.Kind {
		case scopeRequestStepEvent:
			if payload.Schema != scopeRequestStepSchema || payload.RequestID == "" || payload.Sequence < 1 ||
				(payload.Outcome != "accepted" && payload.Outcome != "existing") ||
				scope.request == nil || scope.request.id != payload.RequestID {
				return nil, invalidScopeHistory("a scope cancellation step does not match the scope's request")
			}
		case scopeRequestedEvent:
			if scope.request != nil {
				return nil, invalidScopeHistory("a scope holds two accepted requests")
			}
			request, err := readScopeRequest(payload, event)
			if err != nil {
				return nil, err
			}
			scope.request = request
		case scopeConflictEvent:
			// The scope keeps its accepted request. The conflict is a record.
		case scopePreparedEvent, scopeDeliveredEvent:
			if err := scopes.boundary(scope, payload, event); err != nil {
				return nil, err
			}
		}
	}
	return scopes, nil
}

func (scopes *scopeHistory) open(payload scopeEventPayload) error {
	if payload.Schema != scopeSchema || payload.ScopeID == "" || payload.ScopeID == rootScope ||
		payload.Parent == nil || payload.Shield == nil || payload.Sequence < 1 || scopes.byID[payload.ScopeID] != nil ||
		(*payload.Parent != rootScope && scopes.byID[*payload.Parent] == nil) {
		return invalidScopeHistory("invalid scope opening")
	}
	scopes.byID[payload.ScopeID] = &scopeRecord{
		id: payload.ScopeID, parent: *payload.Parent, shielded: *payload.Shield, sequence: payload.Sequence,
	}
	return nil
}

func readScopeRequest(payload scopeEventPayload, event historyEvent) (*scopeRequestRecord, error) {
	var context scopedContext
	if payload.Schema != scopeRequestSchema || payload.RequestID == "" || json.Unmarshal(payload.Cancellation, &context) != nil ||
		context.Root.RequestID == "" ||
		context.Schema != scopedContextSchema || context.Root.Schema != cancellationContextSchema ||
		len(context.Lineage) == 0 || context.Lineage[len(context.Lineage)-1].ScopeID != payload.ScopeID ||
		context.Root.RequestedAt.IsZero() {
		return nil, invalidScopeHistory("a scope request has an invalid cancellation context")
	}
	deadline := context.Lineage[len(context.Lineage)-1].Deadline
	if deadline.IsZero() {
		deadline = context.Root.Deadline
	}
	return &scopeRequestRecord{
		id: payload.RequestID, event: event.Sequence,
		cause: workflow.CancellationError{
			ScopeID: payload.ScopeID, RequestID: context.Root.RequestID, Reason: context.Root.Reason,
			RequestedAt: context.Root.RequestedAt, CleanupDeadline: deadline, Cause: workflow.CancellationRequested,
		},
	}, nil
}

func (scopes *scopeHistory) boundary(scope *scopeRecord, payload scopeEventPayload, event historyEvent) error {
	preparing := event.Kind == scopePreparedEvent
	schema := scopeDeliverySchema
	if preparing {
		schema = scopePreparationSchema
	}
	boundary := cancellationBoundary{Operation: payload.Sequence, Kind: payload.CallKind}
	switch boundary.Kind {
	case "activity", "timer", "child", localActivityKind, "signal", "condition":
	default:
		return invalidScopeHistory("a scope delivery has a boundary this worker does not author")
	}
	if payload.Schema != schema || scope.request == nil || payload.RequestID != scope.request.id || boundary.Operation < 1 ||
		(payload.Span != nil && *payload.Span != 1) || payload.Operation != nil ||
		(payload.OperationRun != nil && *payload.OperationRun != 1) || event.Recorded.IsZero() || event.ID == "" {
		return invalidScopeHistory("a scope delivery does not match its scope's request")
	}
	record := &scopeBoundaryRecord{
		cancellationBoundary: boundary, requestID: payload.RequestID, event: event.Sequence, eventID: event.ID, at: event.Recorded,
	}
	if preparing {
		if scope.prepared != nil {
			return invalidScopeHistory("a scope was prepared twice")
		}
		for _, member := range payload.Descendants {
			descendant := scopes.byID[member.ScopeID]
			if descendant == nil || !scopes.descendsFrom(descendant, scope) {
				return invalidScopeHistory("a scope preparation froze a scope outside its subtree")
			}
			if descendant.coveredBy == nil {
				descendant.coveredBy = scope
			}
			record.descendants = append(record.descendants, member.ScopeID)
		}
		scope.prepared = record
		return nil
	}
	if scope.prepared == nil || scope.delivered != nil || scope.prepared.cancellationBoundary != boundary ||
		payload.Preparation != scope.prepared.eventID || event.Sequence <= scope.prepared.event {
		return invalidScopeHistory("a scope delivery does not follow its preparation")
	}
	scope.delivered = record
	return nil
}

// descendsFrom reports whether scope is ancestor or one of its unshielded
// descendants.
func (scopes *scopeHistory) descendsFrom(scope, ancestor *scopeRecord) bool {
	for current := scope; current != nil; current = scopes.byID[current.parent] {
		if current == ancestor {
			return true
		}
		if current.shielded {
			return false
		}
	}
	return false
}

// settled reports whether the scope's cancellation has been delivered,
// directly or with an ancestor's delivery.
func (scope *scopeRecord) settled() bool {
	return scope.delivered != nil || (scope.coveredBy != nil && scope.coveredBy.delivered != nil)
}

// pending returns the outermost scope enclosing an operation in scope id
// whose accepted request has not been delivered. A shielded scope stops
// the search: its parent's cancellation does not reach it.
func (scopes *scopeHistory) pending(id string) *scopeRecord {
	var target *scopeRecord
	for current := scopes.scope(id); current != nil; current = scopes.byID[current.parent] {
		if current.request != nil && !current.settled() {
			target = current
		}
		if current.shielded {
			break
		}
	}
	return target
}

// delivered returns the outermost scope enclosing an operation in scope id
// whose cancellation the workflow has received before the step at cursor. A
// shielded scope stops the search, as it does for pending.
func (scopes *scopeHistory) delivered(id string, cursor int) *scopeRecord {
	if scopes == nil {
		return nil
	}
	var cancelled *scopeRecord
	for current := scopes.scope(id); current != nil; current = scopes.byID[current.parent] {
		if current.delivered != nil && current.delivered.Operation <= cursor {
			cancelled = current
		}
		if current.shielded {
			break
		}
	}
	return cancelled
}

// uncancelled returns the nearest scope, from id outwards, whose cancellation
// the workflow hasn't received before the step at cursor.
func (scopes *scopeHistory) uncancelled(id string, cursor int) string {
	for {
		cancelled := scopes.delivered(id, cursor)
		if cancelled == nil {
			return id
		}
		id = cancelled.parent
	}
}

// scopeStep is the replay projection of a scope opening or request.
type scopeStep struct {
	scope   *scopeRecord
	request bool
	taskID  string
}

type scopedEventPayload struct {
	ScopeID  string `json:"cancellation_scope_id"`
	Activity struct {
		ScopeID string `json:"cancellation_scope_id"`
	} `json:"activity"`
	Stop *struct {
		Schema  string `json:"schema"`
		ScopeID string `json:"scope_id"`
	} `json:"cancellation_scope"`
}

func readScopedEvent(event historyEvent) (scopedEventPayload, error) {
	var payload scopedEventPayload
	if err := json.Unmarshal(event.Payload, &payload); err != nil {
		return payload, errors.New("invalid workflow history payload")
	}
	return payload, nil
}

// collectScopeEvent projects the events of cancellation scopes. It reports
// whether the event was handled.
func collectScopeEvent(event historyEvent, scopes *scopeHistory, steps, held *[]replayStep) (bool, error) {
	switch event.Kind {
	case scopeRequestedEvent, scopeConflictEvent, scopePreparedEvent:
		return true, nil
	case scopeOpenedEvent, scopeRequestStepEvent:
		var payload scopeEventPayload
		if err := json.Unmarshal(event.Payload, &payload); err != nil {
			return true, errors.New("invalid workflow history payload")
		}
		if payload.Sequence != len(*steps)+len(*held)+1 {
			return true, errors.New("cancellation scope step is outside sequential replay order")
		}
		scope := scopes.scope(payload.ScopeID)
		step := replayStep{
			scopeStep: &scopeStep{scope: scope, request: event.Kind == scopeRequestStepEvent, taskID: selectionTaskID(event.TaskID)},
			openedAt:  event.Sequence, resolvedAt: event.Sequence, resolved: event.Recorded,
		}
		if step.scopeStep.request {
			*held = append(*held, step)
			return true, nil
		}
		closeCancelledWait(*steps)
		if !acceptsNextSchedule(*steps, parallelBarrierMember{}) {
			return true, errors.New("cancellation scope opening is outside sequential replay order")
		}
		*steps = append(*steps, step)
		return true, nil
	case scopeDeliveredEvent:
		var payload scopeEventPayload
		if err := json.Unmarshal(event.Payload, &payload); err != nil {
			return true, errors.New("invalid workflow history payload")
		}
		scope := scopes.scope(payload.ScopeID)
		delivery := scope.delivered
		switch {
		case delivery.Operation == len(*steps)+1:
			*steps = append(*steps, replayStep{
				scopeDelivery: scope, scopeKind: delivery.Kind, cancelledBeforeSchedule: true,
				openedAt: event.Sequence, resolvedAt: event.Sequence, resolved: event.Recorded,
			})
		case delivery.Operation <= len(*steps):
			step := &(*steps)[delivery.Operation-1]
			if step.cancellationKind() != delivery.Kind || step.scopeDelivery != nil ||
				!scopes.descendsFrom(scopes.scope(step.scope), scope) {
				return true, errors.New("cancellation scope delivery does not match its operation")
			}
			step.scopeDelivery = scope
			if step.resolved.IsZero() {
				step.resolved, step.resolvedAt = event.Recorded, event.Sequence
			}
		default:
			return true, errors.New("cancellation scope delivery is outside sequential replay order")
		}
		return true, nil
	case signalWaitCancelledEvent, conditionWaitCancelledEvent:
		return recordScopedWaitStop(event, scopes, *steps)
	case "ActivityCancelled", "TimerCancelled", "ChildCancellationRequested", "ChildCancellationResolved":
		scoped, err := readScopedEvent(event)
		if err != nil || scoped.Stop == nil {
			return err != nil, err
		}
		var sequence struct {
			Index     int    `json:"sequence"`
			TimerKind string `json:"timer_kind"`
		}
		_ = json.Unmarshal(event.Payload, &sequence)
		if event.Kind == "TimerCancelled" && sequence.TimerKind == "condition_timeout" {
			return true, recordScopedConditionTimeout(event, scoped, scopes, *steps)
		}
		schema := map[string]string{
			"ActivityCancelled": scopedActivityStopSchema, "TimerCancelled": scopedTimerStopSchema,
			"ChildCancellationRequested": scopedChildStopSchema, "ChildCancellationResolved": scopedChildStopSchema,
		}[event.Kind]
		scope := scopes.scope(scoped.Stop.ScopeID)
		if scoped.Stop.Schema != schema || scope == nil || sequence.Index < 1 || sequence.Index > len(*steps) {
			return true, errors.New("cancellation scope stop does not match a scoped operation")
		}
		step := &(*steps)[sequence.Index-1]
		kind := map[string]string{"ActivityCancelled": "activity", "TimerCancelled": "timer"}[event.Kind]
		if kind == "" {
			kind = "child"
		}
		if kind == "activity" && step.activity != nil && step.activity.local {
			kind = localActivityKind
		}
		if step.cancellationKind() != kind || !scopes.descendsFrom(scopes.scope(step.scope), scope) {
			return true, errors.New("cancellation scope stop does not match a scoped operation")
		}
		if step.scopedAbandon() {
			// Native never fences an abandon activity (Server #1808).
			return true, errors.New("cancellation scope stop fences an abandon activity")
		}
		step.scopeStopped = true
		if kind != "child" && step.resolved.IsZero() {
			step.resolved, step.resolvedAt = event.Recorded, event.Sequence
		}
		return true, nil
	}
	return false, nil
}

// lastOperation is the number of steps through the last operation, before
// the scope cancellation requests that an update handler recorded while
// that operation was open. History records an outcome of that operation,
// such as an activity's, a timer's or a child's, or a signal for its wait,
// after those requests and before the scope's delivery (#424, #426).
func lastOperation(steps []replayStep) int {
	end := len(steps)
	for end > 0 && steps[end-1].scopeStep != nil && steps[end-1].scopeStep.request {
		end--
	}
	return end
}

// settledByScope reports an event that reports a scoped operation's own
// outcome after the scope stopped it, or that its child moved to another run.
// The workflow sees the scope's cancellation at that operation instead.
func settledByScope(event historyEvent, steps []replayStep) bool {
	switch event.Kind {
	case "ActivityCancellationAcknowledged", "ChildRunStarted", "ChildRunCompleted", "ChildRunFailed", "ChildRunCancelled", "ChildRunTerminated":
	default:
		return false
	}
	var payload struct {
		Index int `json:"sequence"`
	}
	if json.Unmarshal(event.Payload, &payload) != nil || payload.Index < 1 || payload.Index > len(steps) {
		return false
	}
	step := steps[payload.Index-1]
	return step.scope != "" && (step.scopeStopped || step.scopeDelivery != nil)
}

// memberScope is the scope an operation step joined.
func (step replayStep) memberScope() string {
	if step.scope == "" {
		return rootScope
	}
	return step.scope
}

// scopeIntent is a protocol call that the claim must make before the
// workflow can continue: open a scope, or prepare or deliver one.
type scopeIntent struct {
	route     string
	sequence  int
	parent    string
	shielded  bool
	scopeID   string
	requestID string
	boundary  cancellationBoundary
	// checkpoint holds the commands of this turn that must commit first.
	checkpoint []workflowCommand
	start      int
}

// scopeCommand holds the fields of scope commands.
type scopeCommand struct {
	ScopeID       string  `json:"scope_id,omitempty"`
	Reason        *string `json:"reason,omitempty"`
	CleanupTimout int     `json:"cleanup_timeout_seconds,omitempty"`
	// MemberScope is the cancellation_scope_id of a scoped operation.
	MemberScope string `json:"cancellation_scope_id,omitempty"`
}

// scopeRuntime is the replay side of workflow.WithCancellationScope.
func (r *workflowReplay) scopeRuntime() *workflowcontext.ScopeRuntime {
	return &workflowcontext.ScopeRuntime{
		Open:    r.openScope,
		Request: r.requestScope,
		Enter:   func(scope string) { r.operationScope = scope },
	}
}

// takeScope returns the scope of the operation being dispatched.
func (r *workflowReplay) takeScope() string {
	scope := r.operationScope
	r.operationScope = rootScope
	if scope == "" {
		return rootScope
	}
	return scope
}

func (r *workflowReplay) openScope(parent string, authored *bool, source workflowcontext.Source) (string, error) {
	if err := r.canRun(); err != nil {
		return "", err
	}
	opening := r.cursor < len(r.steps) && r.steps[r.cursor].scopeStep != nil && !r.steps[r.cursor].scopeStep.request
	if opening && r.steps[r.cursor].scopeStep.scope != nil {
		*authored = r.steps[r.cursor].scopeStep.scope.shielded
	}
	shielded := *authored
	if shielded {
		parent = r.scopes.uncancelled(parent, r.cursor)
	}
	if err := r.stepAfterDelivery(parent); err != nil {
		return "", err
	}
	if r.observing && r.cursor == len(r.steps) && r.runOpen {
		// A query or update validation stops at the frontier. A refusal here
		// would send the workflow down a path that its own task doesn't take.
		return "", r.yield(nil)
	}
	if !opening && r.cancellation != nil && !r.canOpenAfterRequest() {
		return "", scopeRefusal(workflow.CancellationScopeRunNotActive,
			"the run's cancellation was requested, so no new cancellation scope can open")
	}
	if r.cursor < len(r.steps) {
		step := r.steps[r.cursor]
		if !opening {
			return "", r.wrongCommand("cancellation scope", step.kind(), source)
		}
		recorded := step.scopeStep.scope
		if recorded == nil || recorded.parent != parent {
			r.fault = shapeMismatch(r.cursor+1, "cancellation scope", "cancellation scope", "recorded_command_detail_mismatch",
				"workflow changed the scope's parent", source)
			return "", r.fault
		}
		r.advanceReplayCursor()
		return recorded.id, nil
	}
	if r.offline {
		// Offline, a scope that history did not record was refused when the
		// run executed.
		return "", r.refuseStep(workflow.CancellationScopeNotSupported,
			"history doesn't record this cancellation scope")
	}
	if err := r.checkpointable(); err != nil {
		return "", err
	}
	r.scopeIntent = &scopeIntent{
		route: "open", sequence: r.nextSequence(), parent: parent, shielded: shielded,
		checkpoint: slices.Clone(r.prefix), start: len(r.steps) + 1,
	}
	return "", r.yield(nil)
}

// canOpenAfterRequest reports whether the claim should ask the Server for a
// new scope although the run's cancellation was requested. The cleanup may
// open one as well. A recorded step at this position shows that the scope was
// refused before, as Servers before 3.77.0 did after the delivery.
func (r *workflowReplay) canOpenAfterRequest() bool {
	return r.cursor == len(r.steps) && !r.offline &&
		r.cancellation.scopeRefused != r.nextSequence() && r.checkpointBlocker() == nil
}

// checkpointable refuses a turn whose earlier commands cannot commit
// before a scope protocol call.
func (r *workflowReplay) checkpointable() error {
	if err := r.checkpointBlocker(); err != nil {
		r.fault = err
		return r.fault
	}
	return nil
}

func (r *workflowReplay) checkpointBlocker() error {
	for index, command := range r.prefix {
		switch command.Type {
		case "open_condition_wait":
			if index+1 < len(r.prefix) && r.prefix[index+1].Type == resolveConditionCommand && r.prefix[index+1].Sequence == command.Sequence {
				continue
			}
			return errors.New("cancellation scope opening or delivery cannot follow an open condition wait in the same workflow task")
		case cancelSelectionCommand, scopeRequestCommand, "open_signal_wait":
			return fmt.Errorf("cancellation scope opening or delivery cannot follow %s in the same workflow task", command.Type)
		case localActivityCommand:
			// Native records a plain local activity only with the task's
			// completion, so no checkpoint can commit it.
			return errors.New("a cancellation scope, a scoped local activity or a local activity in Parallel " +
				"cannot follow a local activity outside every scope in the same workflow task")
		}
	}
	return nil
}

func (r *workflowReplay) requestScope(scopeID string, request workflowcontext.ScopeRequest, source workflowcontext.Source) error {
	if err := r.canRun(); err != nil {
		return err
	}
	scope := r.scopes.scope(scopeID)
	recorded := r.cursor < len(r.steps) && r.steps[r.cursor].scopeStep != nil && r.steps[r.cursor].scopeStep.request
	if scope != nil && scope.request != nil && !recorded {
		// The scope is being cancelled already, so this call had nothing to ask for.
		return nil
	}
	if r.cursor < len(r.steps) {
		step := r.steps[r.cursor]
		if !recorded {
			return r.wrongCommand("scope cancellation request", step.kind(), source)
		}
		if step.scopeStep.scope == nil || step.scopeStep.scope.id != scopeID {
			r.fault = shapeMismatch(r.cursor+1, "scope cancellation request", "scope cancellation request",
				"recorded_command_detail_mismatch", "workflow cancelled a different scope", source)
			return r.fault
		}
		r.advanceReplayCursor()
		return nil
	}
	if r.observing {
		return r.yield(nil)
	}
	if r.offline {
		r.fault = shapeMismatch(r.cursor+1, "scope cancellation request", "recorded completion", "recorded_commands_unconsumed",
			"workflow cancelled a scope beyond its recorded history", source)
		return r.fault
	}
	if scope == nil {
		r.fault = errors.New("workflow cancelled a scope that is not recorded in this run")
		return r.fault
	}
	r.prefix = append(r.prefix, scopeRequestCommandFor(scopeID, request, source))
	// The Server records the request when this task completes and leaves a
	// task to deliver it. End the turn here.
	return r.yield(nil)
}

func scopeRequestCommandFor(scopeID string, request workflowcontext.ScopeRequest, source workflowcontext.Source) workflowCommand {
	return workflowCommand{
		Type: scopeRequestCommand, source: source,
		scopeCommand: scopeCommand{ScopeID: scopeID, Reason: request.Reason, CleanupTimout: request.CleanupTimeoutSeconds},
	}
}

// handlerScopeRuntime lets an update handler request a scope's
// cancellation. A live handler adds the command to its completion. A
// replayed handler matches a recorded request after the open wait. If the
// update failed or has no answer yet, there is none.
func (r *workflowReplay) handlerScopeRuntime(update *workflowUpdate, live bool, authored *[]workflowCommand) *workflowcontext.ScopeRuntime {
	return &workflowcontext.ScopeRuntime{Request: func(scopeID string, request workflowcontext.ScopeRequest, source workflowcontext.Source) error {
		if live {
			if r.scopes.scope(scopeID) == nil {
				return errors.New("update handler cancelled a scope that is not recorded in this run")
			}
			*authored = append(*authored, scopeRequestCommandFor(scopeID, request, source))
			return nil
		}
		if !update.answered || update.failed != "" {
			return nil
		}
		for index := r.nextStep; index < len(r.steps); index++ {
			step := r.steps[index]
			if step.scopeStep == nil || !step.scopeStep.request || r.handlerRequests[index] {
				continue
			}
			if step.scopeStep.scope == nil || step.scopeStep.scope.id != scopeID {
				break
			}
			if r.handlerRequests == nil {
				r.handlerRequests = make(map[int]bool)
			}
			r.handlerRequests[index] = true
			return nil
		}
		r.fault = shapeMismatch(r.cursor+1, "scope cancellation request", "recorded update outcome",
			"recorded_command_detail_mismatch", "update handler cancelled a scope that its recorded completion did not", source)
		return r.fault
	}}
}

// skipHandlerRequests moves the cursor past requests that replayed update
// handlers authored.
func (r *workflowReplay) skipHandlerRequests() {
	for r.cursor < len(r.steps) && r.handlerRequests[r.cursor] {
		r.cursor++
	}
}

// scopeMember refuses an operation that cannot run in scope. In a cancelled
// scope, it returns the cancellation.
func (r *workflowReplay) scopeMember(scope, kind string) error {
	if scope == rootScope {
		return nil
	}
	if err := r.stepAfterDelivery(scope); err != nil {
		return err
	}
	if slices.Contains(scopeMemberKinds, kind) {
		return nil
	}
	return r.refuseStep(workflow.CancellationScopeMemberNotSupported, kind+" cannot run inside a cancellation scope")
}

// scopeBeforeSchedule handles a scope cancellation at an operation that has
// not been scheduled: a recorded delivery there, or a pending request.
func (r *workflowReplay) scopeBeforeSchedule(kind, scope string, source workflowcontext.Source) error {
	if r.cursor < len(r.steps) {
		step := r.steps[r.cursor]
		if step.scopeDelivery == nil || !step.cancelledBeforeSchedule {
			return nil
		}
		if step.scopeKind != kind {
			return r.wrongCommand(scopeOperationKind(kind), scopeOperationKind(step.scopeKind), source)
		}
		return r.raiseScope(step, scope, source)
	}
	return r.requestScopeDelivery(kind, scope, r.nextSequence(), nil)
}

// scopeAtWait handles a scope cancellation at a scheduled operation.
func (r *workflowReplay) scopeAtWait(step replayStep, kind string, source workflowcontext.Source) error {
	if step.scopeDelivery != nil {
		return r.raiseScope(step, step.memberScope(), source)
	}
	return r.requestScopeDelivery(kind, step.memberScope(), r.cursor+1, &step)
}

func scopeOperationKind(kind string) string {
	switch kind {
	case "child":
		return "child workflow"
	case localActivityKind:
		return "local activity"
	}
	return kind
}

func (r *workflowReplay) raiseScope(step replayStep, scope string, source workflowcontext.Source) error {
	delivered := step.scopeDelivery
	if !r.scopes.descendsFrom(r.scopes.scope(scope), delivered) {
		r.fault = shapeMismatch(r.cursor+1, "operation in another scope", "scope cancellation delivery",
			"recorded_command_detail_mismatch", "workflow moved the operation out of the delivered scope", source)
		return r.fault
	}
	if err := r.advance(delivered.delivered.at); err != nil {
		return err
	}
	cause := delivered.request.cause
	return &cause
}

// requestScopeDelivery asks the claim to prepare or deliver a pending
// request of a scope enclosing the operation at sequence.
func (r *workflowReplay) requestScopeDelivery(kind, scope string, sequence int, step *replayStep) error {
	target := r.scopes.pending(scope)
	if target == nil {
		return nil
	}
	if step != nil && (step.passed(target.request.event) || r.wentOn()) {
		return nil
	}
	if step != nil && r.cursor == len(r.steps)-1 && r.observing && r.runOpen {
		// The operation has stopped, but its scope's cancellation isn't
		// delivered yet. A query or a validation still sees the workflow
		// waiting for it, as with a run's cancellation.
		return r.yield(nil)
	}
	if r.offline {
		return nil
	}
	if err := r.runMessages(len(r.steps)-r.cursor, 0); err != nil {
		return err
	}
	if target.prepared != nil && target.prepared.Operation != sequence {
		r.fault = errors.New("cancellation scope delivery was prepared at another operation")
		return r.fault
	}
	if err := r.checkpointable(); err != nil {
		return err
	}
	route := "prepare"
	if target.prepared != nil {
		route = "deliver"
	}
	r.scopeIntent = &scopeIntent{
		route: route, scopeID: target.id, requestID: target.request.id,
		boundary:   cancellationBoundary{Operation: sequence, Kind: kind},
		checkpoint: slices.Clone(r.prefix), start: len(r.steps) + 1,
	}
	return r.yield(nil)
}

func memberScope(scope string) scopeCommand {
	if scope == rootScope {
		return scopeCommand{}
	}
	return scopeCommand{MemberScope: scope}
}

// sameScope refuses a replayed operation that joined another scope.
func (r *workflowReplay) sameScope(step replayStep, scope, kind string, source workflowcontext.Source) error {
	if step.memberScope() == scope {
		return nil
	}
	r.fault = shapeMismatch(r.cursor+1, kind+" in another cancellation scope", kind, "recorded_command_detail_mismatch",
		"workflow changed the cancellation scope of the operation", source)
	return r.fault
}

// beforeSchedule delivers a run or scope cancellation before an operation
// is scheduled. A scoped operation takes only its scopes' cancellations:
// the run's own reaches the next wait outside every scope.
func (r *workflowReplay) beforeSchedule(kind, scope string, source workflowcontext.Source) error {
	if scope == rootScope {
		return r.cancellationBeforeSchedule(kind, source)
	}
	return r.scopeBeforeSchedule(kind, scope, source)
}

// atWait delivers a run or scope cancellation at a scheduled operation.
func (r *workflowReplay) atWait(step replayStep, kind string, source workflowcontext.Source) error {
	if step.memberScope() == rootScope {
		return r.cancellationAtWait(step)
	}
	return r.scopeAtWait(step, kind, source)
}
