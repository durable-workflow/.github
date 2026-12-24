package client

import (
	"context"
	"errors"
	"net/http"
	"net/url"
)

// RepairOutcome reports what a repair did.
type RepairOutcome string

const (
	// RepairDispatched means the Server recovered or created the task that
	// the run's progress depended on and dispatched it.
	RepairDispatched RepairOutcome = "repair_dispatched"
	// RepairNotNeeded means the run already had the task it needed, so the
	// Server changed nothing beyond recording the repair command.
	RepairNotNeeded RepairOutcome = "repair_not_needed"
)

// RepairReceipt identifies the Server's accepted repair command.
type RepairReceipt struct {
	// CommandID identifies the repair command in the run's command record.
	CommandID string
	// Outcome is RepairDispatched or RepairNotNeeded.
	Outcome RepairOutcome
}

// Repair asks the Server to repair the selected run. Repair recovers an open
// run whose progress depends on a task that is missing, overdue, blocked on
// replay or held by an expired lease: the Server returns that task to ready,
// or creates the missing one, dispatches it and records RepairRequested in
// the run's history. A run that already has the task it needs is left alone,
// and the receipt's Outcome is RepairNotNeeded.
//
// The run must still be current and open. A run that is no longer the
// workflow's current run is refused with Code
// "historical_run_command_rejected", and a run that already closed with
// "run_not_active", both with HTTP status 409. Repair sends one request and
// doesn't retry it.
func (h *Handle[Out]) Repair(ctx context.Context) (RepairReceipt, error) {
	const operation = "repair workflow run"
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return RepairReceipt{}, errors.New("repair requires a selected workflow run")
	}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID) + "/repair"
	var response struct {
		WorkflowID    string `json:"workflow_id"`
		RunID         string `json:"run_id"`
		CommandID     string `json:"command_id"`
		CommandStatus string `json:"command_status"`
		Outcome       string `json:"outcome"`
	}
	if err := h.client.request(ctx, operation, http.MethodPost, path, struct{}{}, &response); err != nil {
		return RepairReceipt{}, err
	}
	outcome := RepairOutcome(response.Outcome)
	if response.WorkflowID != h.WorkflowID || response.RunID != h.RunID || response.CommandID == "" ||
		response.CommandStatus != "accepted" || (outcome != RepairDispatched && outcome != RepairNotNeeded) {
		return RepairReceipt{}, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_repair_receipt"}
	}
	return RepairReceipt{CommandID: response.CommandID, Outcome: outcome}, nil
}
