package client

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"unicode/utf8"
)

// TerminationOptions configures a forced termination.
type TerminationOptions struct {
	// Reason is recorded with the termination and shown by the Server and
	// Waterline. It must be valid UTF-8 of at most 1000 characters and may be
	// empty.
	Reason string
}

// TerminationReceipt identifies the Server's terminate command.
type TerminationReceipt struct {
	CommandID string
}

// Terminate closes the selected run immediately with status terminated.
// Unlike Cancel, the workflow runs no cleanup code: the Server
// records the termination, and pending activities, timers and child
// workflows are abandoned according to their own policies. Result then
// returns an *Error with Code "terminated".
//
// The run must still be current and open. A run that already closed is
// refused with Code "run_not_active", and a run that is no longer the
// workflow's current run with "historical_run_command_rejected", both with
// HTTP status 409. Terminate sends one request and doesn't retry it.
func (h *Handle[Out]) Terminate(ctx context.Context, options TerminationOptions) (TerminationReceipt, error) {
	commandID, err := h.closeRun(ctx, "terminate", "terminated", "termination", options.Reason)
	return TerminationReceipt{CommandID: commandID}, err
}

// closeRun sends the terminate or archive command to the selected run
// and returns the accepted command's ID. noun names the command in errors.
func (h *Handle[Out]) closeRun(ctx context.Context, command, outcome, noun, reason string) (string, error) {
	operation := command + " workflow run"
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return "", errors.New(noun + " requires a selected workflow run")
	}
	if !utf8.ValidString(reason) || utf8.RuneCountInString(reason) > 1000 {
		return "", errors.New(noun + " reason must be UTF-8 and at most 1000 characters")
	}
	request := struct {
		Reason string `json:"reason,omitempty"`
	}{Reason: reason}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID) + "/" + command
	var response struct {
		WorkflowID    string `json:"workflow_id"`
		RunID         string `json:"run_id"`
		CommandID     string `json:"command_id"`
		CommandStatus string `json:"command_status"`
		Outcome       string `json:"outcome"`
	}
	if err := h.client.request(ctx, operation, http.MethodPost, path, request, &response); err != nil {
		return "", err
	}
	if response.WorkflowID != h.WorkflowID || response.RunID != h.RunID || response.CommandID == "" ||
		response.CommandStatus != "accepted" || (response.Outcome != outcome && response.Outcome != command+"_not_needed") {
		return "", &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_" + noun + "_receipt"}
	}
	return response.CommandID, nil
}
