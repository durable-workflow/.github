package client

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"time"
	"unicode/utf8"

	"go.durable-workflow.com/sdk/internal/tracewire"
)

// CancelOptions configures a cancellation.
type CancelOptions struct {
	// Reason is recorded with the cancellation and shown by the Server and
	// Waterline. It must be valid UTF-8 of at most 1000 characters and may be
	// empty.
	Reason string
	// CleanupTimeout is how long the workflow may clean up, in whole seconds
	// and at most an hour. Zero leaves it to the Server, which allows ten
	// minutes. When the time is over, the Server closes the run.
	CleanupTimeout time.Duration
}

// CancelReceipt says what the Server recorded. If the run had nothing to clean
// up because no worker ever took it, it closed at once, and RequestID,
// RequestedAt and CleanupDeadline are empty.
type CancelReceipt struct {
	RequestID       string
	RequestedAt     time.Time
	CleanupDeadline time.Time
	// Duplicate says that the run was already being cancelled. The receipt
	// then shows the first request, whose reason and deadline stay.
	Duplicate bool
}

// Cancel asks the workflow to stop. The call that it waits in returns a
// *workflow.CancellationError, so that it can clean up, and the run then closes
// as cancelled. Result returns an *Error with Code "cancelled" once the run has
// closed. Terminate closes a run at once, without cleanup.
//
// The run must still be current and open. A run that already closed is refused
// with Code "run_not_active", and a run that is no longer the workflow's
// current run with "selected_run_not_current", both with HTTP status 409.
// Cancel sends one request and doesn't retry it. Sending it again is safe.
func (h *Handle[Out]) Cancel(ctx context.Context, options CancelOptions) (CancelReceipt, error) {
	const operation = "cancel workflow run"
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return CancelReceipt{}, errors.New("cancellation requires a selected workflow run")
	}
	if !utf8.ValidString(options.Reason) || utf8.RuneCountInString(options.Reason) > 1000 {
		return CancelReceipt{}, errors.New("cancellation reason must be UTF-8 and at most 1000 characters")
	}
	if options.CleanupTimeout < 0 || options.CleanupTimeout%time.Second != 0 || options.CleanupTimeout > time.Hour {
		return CancelReceipt{}, errors.New("cancellation cleanup timeout must be whole seconds within one hour")
	}
	request := struct {
		Reason         string              `json:"reason,omitempty"`
		CleanupSeconds int64               `json:"cleanup_timeout_seconds,omitempty"`
		Trace          *tracewire.Envelope `json:"observability_context,omitempty"`
	}{
		Reason: options.Reason, CleanupSeconds: int64(options.CleanupTimeout / time.Second),
		Trace: h.client.traceContext(ctx, "cancel"),
	}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID) + "/cancel"
	var response struct {
		Accepted   bool   `json:"accepted"`
		Duplicate  bool   `json:"duplicate"`
		Outcome    string `json:"outcome"`
		WorkflowID string `json:"workflow_id"`
		RunID      string `json:"run_id"`
		Request    *struct {
			ID       string    `json:"request_id"`
			At       time.Time `json:"requested_at"`
			Deadline time.Time `json:"cleanup_deadline_at"`
		} `json:"cancellation_request"`
	}
	if err := h.client.request(ctx, operation, http.MethodPost, path, request, &response); err != nil {
		return CancelReceipt{}, err
	}
	if response.Accepted && response.WorkflowID == h.WorkflowID && response.RunID == h.RunID {
		first := response.Request
		switch {
		case first == nil && response.Outcome == "cancelled":
			return CancelReceipt{}, nil
		case first != nil && first.ID != "" && !first.At.IsZero() && first.Deadline.After(first.At):
			return CancelReceipt{
				RequestID: first.ID, RequestedAt: first.At, CleanupDeadline: first.Deadline, Duplicate: response.Duplicate,
			}, nil
		}
	}
	return CancelReceipt{}, &Error{
		Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_cancellation_receipt",
	}
}
