package worker

import (
	"encoding/json"
	"errors"
	"strings"
	"time"
)

type childCancellationEvent struct {
	Policy         string    `json:"policy"`
	ParentRequest  string    `json:"parent_request_id"`
	RootRequest    string    `json:"root_request_id"`
	Deadline       time.Time `json:"cleanup_deadline_at"`
	ChildInstance  string    `json:"child_workflow_instance_id"`
	ChildRun       string    `json:"child_workflow_run_id"`
	ChildRequest   string    `json:"child_request_id"`
	ChildRoot      string    `json:"child_root_request_id"`
	ChildDeadline  time.Time `json:"child_cleanup_deadline_at"`
	RequestOutcome string    `json:"request_outcome"`
	ChildStatus    string    `json:"child_status"`
	TerminalID     string    `json:"child_terminal_history_event_id"`
	TerminalKind   string    `json:"child_terminal_event_type"`
}

func recordChildCancellation(event historyEvent, operation int, steps []replayStep, cancel *cancellationReplay) error {
	if cancel == nil || operation < 1 || operation != len(steps) || event.Sequence <= cancel.request ||
		event.CommandID != cancel.cause.RequestID || event.ID == "" || event.Recorded.IsZero() ||
		(cancel.delivery != 0 && (cancel.Kind != "child" || operation != cancel.Operation ||
			event.Sequence >= cancel.delivery || event.Recorded.After(cancel.at))) {
		return errors.New("child cancellation event is outside its recorded request")
	}
	step := &steps[operation-1]
	child := step.child
	if child == nil || child.identity.RunNumber == 0 {
		return errors.New("child cancellation event has no active child")
	}
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return err
	}
	var marker childCancellationEvent
	if err := json.Unmarshal(event.Payload, &marker); err != nil ||
		marker.Policy != child.identity.Cancellation || (marker.Policy != "try_cancel" && marker.Policy != "wait_cancellation_completed") ||
		marker.ParentRequest != cancel.cause.RequestID || cancel.rootID == "" || marker.RootRequest != cancel.rootID ||
		!marker.Deadline.Equal(cancel.cause.CleanupDeadline) ||
		marker.ChildInstance != child.identity.InstanceID || marker.ChildRun != child.identity.ChildRunID {
		return errors.New("child cancellation event does not match its recorded call")
	}
	if event.Kind == "ChildCancellationRequested" {
		if child.requestedStop != nil || child.terminalKind != "" || marker.RequestOutcome == "" ||
			(marker.RequestOutcome == "accepted" && (marker.ChildRequest == "" || marker.ChildRoot != marker.RootRequest ||
				!marker.ChildDeadline.Equal(marker.Deadline))) {
			return errors.New("child cancellation request does not match an open child")
		}
		child.requestedStop = &marker
		return nil
	}
	terminal := strings.TrimPrefix(child.terminalKind, "ChildRun")
	if child.resolvedStop || step.resolvedAt <= cancel.request || marker.TerminalID == "" ||
		marker.TerminalKind != "Workflow"+terminal || marker.ChildStatus != strings.ToLower(terminal) {
		return errors.New("child cancellation resolution does not match its recorded terminal outcome")
	}
	if request := child.requestedStop; request != nil && request.RequestOutcome == "accepted" &&
		(marker.ChildRequest != request.ChildRequest || marker.ChildRoot != request.ChildRoot ||
			!marker.ChildDeadline.Equal(request.ChildDeadline)) {
		return errors.New("child cancellation resolution does not match the accepted child request")
	}
	child.resolvedStop = true
	return nil
}

func (step replayStep) validateChildCancellation() error {
	child := step.child
	switch childPolicy(child.identity.Cancellation) {
	case "abandon":
		return nil
	case "try_cancel":
		if child.resolvedStop || (child.requestedStop != nil && child.terminalKind == "") {
			return nil
		}
	case "wait_cancellation_completed":
		if child.resolvedStop {
			return nil
		}
	}
	return errors.New("workflow cancellation lacks the required child request or resolution")
}
