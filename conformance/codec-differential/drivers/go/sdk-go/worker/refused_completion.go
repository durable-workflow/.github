package worker

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"go.durable-workflow.com/sdk/internal/transport"
)

// workflowTaskCompletionRefused is the failure reason the SDKs share. The
// Server reads the reason first. This one names no replay failure, so the
// Server retries the task with a growing delay and never blocks the run.
const workflowTaskCompletionRefused = "workflow_task_completion_refused"

// failRefusedCompletion reports a workflow task whose completion the Server
// refused, so the Server can hand it out again at once. Without the report the
// claim stays with this worker until its lease ends, and a cancelled run can
// lose its cleanup in that time.
func (r *Registration) failRefusedCompletion(ctx context.Context, path string, claim *workflowClaim, err error) error {
	refusal := refusedCompletion(err)
	if refusal == nil {
		return nil
	}
	return r.reportWorkflowTaskFailure(ctx, path, claim, workflowTaskFailure{
		Type:    "WorkflowTaskCompletionRefused",
		Message: fmt.Sprintf("The Server refused the workflow task's completion: %s (HTTP %d)", refusal.Code, refusal.StatusCode),
		Reason:  workflowTaskCompletionRefused,
	})
}

// refusedCompletion returns the refusal when the Server read the completion
// and turned it down while the task still belongs to this worker.
func refusedCompletion(err error) *transport.Error {
	var refusal *transport.Error
	if !errors.As(err, &refusal) || refusal.StatusCode < http.StatusBadRequest ||
		refusal.StatusCode >= http.StatusInternalServerError {
		return nil
	}
	switch refusal.StatusCode {
	case http.StatusUnauthorized, http.StatusForbidden, http.StatusNotFound, http.StatusRequestTimeout, http.StatusTooManyRequests:
		return nil
	}
	if strings.HasPrefix(refusal.Code, "worker_") {
		return nil
	}
	switch refusal.Code {
	case "already_completed", "conflicting_completion", "lease_credential_mismatch", "lease_expired",
		"lease_owner_mismatch", "run_already_closed", "run_closed", "stale_attempt", "stale_worker_registration",
		"storage_pressure", "task_not_found", "task_not_leased", "workflow_task_attempt_mismatch":
		return nil
	}
	return refusal
}
