package client

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"unicode/utf8"
)

// RedriveOptions configures Redrive.
type RedriveOptions struct {
	// RequestID labels the redrive command in the Server's command record.
	// It must be valid UTF-8 of at most 191 characters, and may be empty.
	// A request ID that an earlier redrive of the same workflow already
	// used is refused with Code "request_id_already_used".
	RequestID string
}

// RedriveReceipt describes the run that a redrive started.
type RedriveReceipt struct {
	// SourceRunID is the failed run that was redriven.
	SourceRunID string
	// ResumeStepSequence is the command sequence where the new run picks
	// up the failed run's work. The new run reuses the recorded results
	// of the steps before it.
	ResumeStepSequence int
}

// Redrive continues the selected failed run in a new run of the same
// workflow. The new run replays the failed run's history up to the step
// that failed, reusing its completed activity results, timers, side effects
// and version markers, and then runs the failed step again. Redrive returns
// a handle that selects the new run.
//
// The Server compares workflow definitions by revision, so the run must
// have started from a workflow registered with
// worker.WorkflowRegistrationOptions.Revision, and the workers on its queue
// must still register that revision. Otherwise the Server refuses with Code
// "workflow_definition_unavailable_or_changed". A run is redrivable from an
// activity failure that the workflow returned, alone or wrapped, from a Go
// worker of this release or later.
//
// Redriving a run that was already redriven returns its existing successor
// rather than starting another run. The Server refuses a run that didn't
// fail with Code "run_not_failed", and a run it can't redrive with another
// Code and HTTP status 409, for example "unrecorded_failure_boundary" when
// the run didn't fail on an activity, or
// "service_redrive_history_not_qualified" when the failed run had applied a
// signal or update or completed a child call before it failed. Redrive sends
// one request and doesn't retry it.
func (h *Handle[Out]) Redrive(ctx context.Context, options RedriveOptions) (*Handle[Out], RedriveReceipt, error) {
	const operation = "redrive workflow run"
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return nil, RedriveReceipt{}, errors.New("redrive requires a selected workflow run")
	}
	if !utf8.ValidString(options.RequestID) || utf8.RuneCountInString(options.RequestID) > 191 ||
		(options.RequestID != "" && strings.TrimSpace(options.RequestID) == "") {
		return nil, RedriveReceipt{}, errors.New("redrive request ID must be UTF-8 of at most 191 characters and not blank")
	}
	request := struct {
		RequestID string `json:"request_id,omitempty"`
	}{RequestID: options.RequestID}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID) + "/redrive"
	var response struct {
		WorkflowID    string `json:"workflow_id"`
		SourceRunID   string `json:"continued_from_run_id"`
		RunID         string `json:"run_id"`
		Resume        *int   `json:"resume_step_sequence"`
		CommandStatus string `json:"command_status"`
		Outcome       string `json:"outcome"`
	}
	if err := h.client.request(ctx, operation, http.MethodPost, path, request, &response); err != nil {
		return nil, RedriveReceipt{}, err
	}
	if response.WorkflowID != h.WorkflowID || response.SourceRunID != h.RunID || response.RunID == "" ||
		response.RunID == h.RunID || response.Resume == nil || *response.Resume < 1 ||
		response.CommandStatus != "accepted" || response.Outcome != "redriven" {
		return nil, RedriveReceipt{}, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_redrive_receipt"}
	}
	successor := &Handle[Out]{WorkflowID: h.WorkflowID, RunID: response.RunID, client: h.client}
	return successor, RedriveReceipt{SourceRunID: h.RunID, ResumeStepSequence: *response.Resume}, nil
}
