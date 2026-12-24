package client

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"

	"go.durable-workflow.com/sdk"
)

// Description is the Server's current view of one workflow run.
type Description struct {
	// WorkflowID is the external workflow instance ID.
	WorkflowID string
	// RunID identifies the described run.
	RunID string
	// WorkflowType is the workflow's wire name.
	WorkflowType string
	// TaskQueue is the queue that serves the run.
	TaskQueue string
	// Status is the run status, such as running, waiting, completed or failed.
	Status durableworkflow.RunStatus
	// ClosedReason explains how a closed run ended. It is empty while the run is open.
	ClosedReason durableworkflow.ClosedReason
	// Closed reports whether the run has reached a terminal status.
	Closed bool
	// CurrentRun reports whether this is the workflow's current run.
	CurrentRun bool
	// memo and searchAttributes hold the described JSON objects, as text so
	// that a Description stays comparable.
	memo, searchAttributes string
}

type describeResponse struct {
	WorkflowID       string          `json:"workflow_id"`
	RunID            string          `json:"run_id"`
	WorkflowType     string          `json:"workflow_type"`
	TaskQueue        string          `json:"task_queue"`
	Status           string          `json:"status"`
	ClosedReason     string          `json:"closed_reason"`
	IsTerminal       bool            `json:"is_terminal"`
	IsCurrentRun     bool            `json:"is_current_run"`
	Memo             json.RawMessage `json:"memo"`
	SearchAttributes json.RawMessage `json:"search_attributes"`
}

// Memo returns the run's memo as the Server describes it: the memo set at
// start, changed by workflow.UpsertMemo and inherited across continue-as-new.
// Each call returns a new map. It is nil when the run has no memo.
func (d Description) Memo() map[string]any { return describedObject(d.memo) }

// SearchAttributes returns the run's indexed search attributes as the Server
// describes them: those set at start or by a schedule and changed by
// workflow.UpsertSearchAttributes. Each call returns a new map. It is nil
// when the run has none.
func (d Description) SearchAttributes() map[string]any { return describedObject(d.searchAttributes) }

// describedText keeps a described JSON object, or "" for an absent or empty
// one. PHP-compatible writers spell an empty object [].
func describedText(raw json.RawMessage) string {
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil || len(fields) == 0 {
		return ""
	}
	return string(raw)
}

func describedObject(text string) map[string]any {
	if text == "" {
		return nil
	}
	var fields map[string]any
	if json.Unmarshal([]byte(text), &fields) != nil {
		return nil
	}
	return fields
}

func (r describeResponse) description() Description {
	return Description{
		WorkflowID:   r.WorkflowID,
		RunID:        r.RunID,
		WorkflowType: r.WorkflowType,
		TaskQueue:    r.TaskQueue,
		Status:       durableworkflow.RunStatus(r.Status),
		ClosedReason: durableworkflow.ClosedReason(r.ClosedReason),
		Closed:       r.IsTerminal,
		CurrentRun:   r.IsCurrentRun,
		memo:         describedText(r.Memo), searchAttributes: describedText(r.SearchAttributes),
	}
}

// SelectWorkflow resolves the current run of workflowID with one request and
// binds it to c, so an application can address a workflow by the ID it chose
// at start without storing the run ID. The handle keeps that run: after a
// continue-as-new, call SelectWorkflow again to follow the newer run.
//
// An unknown workflow returns an *Error with Code "instance_not_found" and
// StatusCode 404.
func SelectWorkflow[Out any](ctx context.Context, c *Client, workflowID string) (*Handle[Out], error) {
	const operation = "describe workflow"
	if c == nil || c.http == nil {
		return nil, errors.New("select workflow requires a configured client")
	}
	if !workflowIDPattern.MatchString(workflowID) {
		return nil, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	var response describeResponse
	if err := c.request(ctx, operation, http.MethodGet, "/api/workflows/"+url.PathEscape(workflowID), nil, &response); err != nil {
		return nil, err
	}
	if response.WorkflowID != workflowID || response.RunID == "" {
		return nil, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	return &Handle[Out]{WorkflowID: response.WorkflowID, RunID: response.RunID, client: c}, nil
}

// Describe reads the selected run's status without waiting for it to close.
func (h *Handle[Out]) Describe(ctx context.Context) (Description, error) {
	const operation = "describe workflow run"
	if h == nil || h.client == nil || h.client.http == nil {
		return Description{}, errors.New("describe workflow run requires a configured handle")
	}
	if !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return Description{}, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID)
	var response describeResponse
	if err := h.client.request(ctx, operation, http.MethodGet, path, nil, &response); err != nil {
		return Description{}, err
	}
	if response.WorkflowID != h.WorkflowID || response.RunID != h.RunID {
		return Description{}, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	return response.description(), nil
}
