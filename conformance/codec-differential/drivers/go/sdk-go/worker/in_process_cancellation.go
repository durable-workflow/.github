package worker

import (
	"errors"
	"fmt"
	"maps"
	"time"
)

// inProcessCleanup is the time a cancelled run has to clean up, as on a Server.
const inProcessCleanup = 600 * time.Second

var errInProcessScope = errors.New("RunWorkflowInProcess can't cancel a scope, or a run that waits inside one: " +
	"test that against a Server with the workflowtest module")

func (run *inProcessRun) requestID() string { return run.runID + "-cancellation" }

// recordUnderRequest records an event that belongs to the cancellation request.
func (run *inProcessRun) recordUnderRequest(kind string, fields map[string]any) error {
	fields["workflow_command_id"] = run.requestID()
	if err := run.record(kind, run.now, fields); err != nil {
		return err
	}
	run.events[len(run.events)-1].CommandID = run.requestID()
	return nil
}

func (run *inProcessRun) requestCancellation(reason string) error {
	if run.cancelled {
		return nil
	}
	id := run.requestID()
	run.cancelled, run.cleanupEnd = true, run.now.Add(inProcessCleanup)
	run.cancellation = map[string]any{
		"schema": cancellationContextSchema, "request_id": id, "root_request_id": id,
		"root_workflow_instance_id": run.workflowID, "root_workflow_run_id": run.runID, "parent_request_id": nil,
		"reason": reason, "requester": map[string]any{"type": "test", "label": "RunWorkflowInProcess"}, "source": "test",
		"requested_at": run.now, "cleanup_deadline_at": run.cleanupEnd,
		"lineage": []any{map[string]any{"request_id": id, "workflow_instance_id": run.workflowID, "workflow_run_id": run.runID}},
	}
	return run.recordUnderRequest(cancellationRequestedEvent, map[string]any{
		"workflow_instance_id": run.workflowID, "workflow_run_id": run.runID, "command_type": "request_cancellation",
		"reason": reason, "cleanup_deadline_at": run.cleanupEnd, "cancellation": run.cancellation,
	})
}

// deliverCancellation stops the operation that the workflow waits for and
// records the delivery there.
func (run *inProcessRun) deliverCancellation(boundary cancellationBoundary) error {
	span := max(boundary.Span, 1)
	for sequence := boundary.Operation; sequence < boundary.Operation+span; sequence++ {
		step := run.open[sequence]
		if step == nil {
			continue
		}
		delete(run.open, sequence)
		if err := run.stop(step); err != nil {
			return err
		}
	}
	run.delivered = true
	fields := map[string]any{
		"workflow_run_id": run.runID, "sequence": boundary.Operation, "call_kind": boundary.Kind, "cancellation": run.cancellation,
	}
	if boundary.Kind == "parallel" {
		fields["sequence_span"] = span
	}
	if err := run.recordUnderRequest(cancellationDeliveredEvent, fields); err != nil {
		return err
	}
	run.delivery, run.deliverySequence = run.events[len(run.events)-1].ID, boundary.Operation
	return nil
}

// stop records what a Server records when a run's cancellation ends a step.
func (run *inProcessRun) stop(step *inProcessStep) error {
	switch step.command.Type {
	case "start_timer":
		step.timer["status"] = "cancelled"
		return run.recordUnderRequest("TimerCancelled", with(step.fields, map[string]any{"cancelled_at": run.now}))
	case "open_condition_wait":
		if step.timer == nil {
			return nil
		}
		step.timer["status"] = "cancelled"
		return run.recordUnderRequest("TimerCancelled", with(step.conditionTimer(), map[string]any{"cancelled_at": run.now}))
	case "schedule_activity":
		if step.command.CancellationPolicy == "abandon" {
			return nil
		}
		step.record["status"], step.record["closed_at"] = "cancelled", run.now
		if err := run.recordUnderRequest("ActivityCancelled", with(step.fields, map[string]any{"cancelled_at": run.now})); err != nil {
			return err
		}
		stopped := run.events[len(run.events)-1].ID
		if step.attempt == 0 {
			return nil
		}
		return run.recordUnderRequest("ActivityCancellationAcknowledged", with(step.fields, map[string]any{
			"cancellation_history_event_id": stopped, "request_id": run.requestID(), "root_request_id": run.requestID(),
			"cleanup_deadline_at": run.cleanupEnd, "callback_state": "stopped", "acknowledged_at": run.now,
		}))
	case "start_child_workflow":
		return run.stopChild(step)
	}
	return nil
}

// stopChild cancels a child, which ends at once.
func (run *inProcessRun) stopChild(step *inProcessStep) error {
	policy := childPolicy(step.command.CancellationPolicy)
	if policy == "abandon" {
		return nil
	}
	request := step.id + "-cancellation"
	marker := map[string]any{
		"sequence": step.command.Sequence, "policy": policy, "parent_request_id": run.requestID(), "root_request_id": run.requestID(),
		"cleanup_deadline_at": run.cleanupEnd, "child_workflow_instance_id": step.fields["child_workflow_instance_id"],
		"child_workflow_run_id": step.id, "child_request_id": request, "child_root_request_id": run.requestID(),
		"child_cleanup_deadline_at": run.cleanupEnd,
	}
	if err := run.recordUnderRequest("ChildCancellationRequested", with(marker, map[string]any{"request_outcome": "accepted"})); err != nil {
		return err
	}
	if policy != "wait_cancellation_completed" {
		return nil
	}
	if err := run.record("ChildRunCancelled", run.now, with(step.fields, map[string]any{
		"child_status": "cancelled", "closed_reason": "cancelled", "closed_at": run.now,
		"failure_id": step.id + "-failure", "failure_category": "cancelled",
		"exception_class": "WorkflowCancelled", "message": "Workflow cancelled.",
	})); err != nil {
		return err
	}
	return run.recordUnderRequest("ChildCancellationResolved", with(marker, map[string]any{
		"child_status": "cancelled", "child_terminal_history_event_id": step.id + "-closed", "child_terminal_event_type": "WorkflowCancelled",
	}))
}

// recordCancelled closes the run after its cleanup, which returned err.
func (run *inProcessRun) recordCancelled(err error) error {
	reason, outcome, message := "cancelled", "completed", "Workflow cancelled: Cooperative cancellation completed."
	var failed map[string]any
	if err != nil && !onlyCancelled(err) {
		failure := workflowRunFailure(err)
		reason, outcome, message = "cleanup_failed", cleanupFailed, "Workflow cancelled: "+run.cancellation["reason"].(string)+" (The cleanup failed: "+failure.Type+": "+failure.Message+")"
		failed = map[string]any{"type": failure.Type, "message": failure.Message}
	}
	return run.recordUnderRequest("WorkflowCancelled", map[string]any{
		"workflow_instance_id": run.workflowID, "workflow_run_id": run.runID,
		"failure_id": run.runID + "-failure", "failure_category": "cancelled", "closed_reason": reason,
		"message": message,
		"cancellation_cleanup": map[string]any{
			"request_id": run.requestID(), "outcome": outcome, "failure": failed, "cleanup_deadline_at": run.cleanupEnd,
			"delivery_history_event_id": run.delivery, "delivery_sequence": run.deliverySequence, "finished_at": run.now,
		},
	})
}

// openScope records a cancellation scope. Its cancellation needs a Server.
func (run *inProcessRun) openScope(intent *scopeIntent) error {
	if intent.route != "open" {
		return errInProcessScope
	}
	scope := fmt.Sprintf("scope-%d", intent.sequence)
	if !intent.shielded {
		run.reached[scope] = intent.parent
	}
	return run.record(scopeOpenedEvent, run.now, map[string]any{
		"schema": scopeSchema, "workflow_run_id": run.runID, "sequence": intent.sequence, "scope_id": scope,
		"parent_scope_id": intent.parent, "shield_parent": intent.shielded,
	})
}

// scopeCancelled reports a run cancellation that reaches the scope of an open
// step. A shielded scope ends first.
func (run *inProcessRun) scopeCancelled() error {
	if !run.cancelled || run.delivered {
		return nil
	}
	for _, step := range run.open {
		scope, reached := step.command.MemberScope, false
		for scope != "" {
			if scope, reached = run.reached[scope]; reached && scope == rootScope {
				return errInProcessScope
			}
		}
	}
	return nil
}

// with returns the fields of base and extra.
func with(base, extra map[string]any) map[string]any {
	fields := maps.Clone(base)
	maps.Copy(fields, extra)
	return fields
}
