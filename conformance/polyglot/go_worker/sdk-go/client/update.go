package client

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"
	"time"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/payload"
)

// UpdateOptions configures admission of a workflow update.
type UpdateOptions struct {
	// RequestID identifies the same submission across retries. When it is
	// empty, StartUpdate generates one and returns it with the outcome.
	RequestID string
}

// PreparedUpdate holds a keyed update with its original encoded input. Save
// its JSON before submitting if the retry can cross a process boundary.
type PreparedUpdate[Out any] struct{ command preparedCommand }

// PrepareUpdate validates the destination and encodes the input without
// submitting the update. It allocates a request ID when options omits one.
func PrepareUpdate[In, Out, RunOut any](h *Handle[RunOut], ref durableworkflow.UpdateRef[In, Out], input In, options UpdateOptions) (PreparedUpdate[Out], error) {
	name, err := updateTarget(h, ref)
	if err != nil {
		return PreparedUpdate[Out]{}, err
	}
	if !validPreparedRun(h.RunID) || !validPreparedName(name) || !validPreparedNamespace(h.client.http.Namespace()) {
		return PreparedUpdate[Out]{}, errors.New("invalid prepared update destination")
	}
	requestID, err := updateRequestID(options)
	if err != nil {
		return PreparedUpdate[Out]{}, err
	}
	arguments, err := h.client.encodeArguments(payload.UpdateInput, []any{input})
	if err != nil {
		return PreparedUpdate[Out]{}, err
	}
	command := newPreparedCommand(h.client, "update", payload.UpdateInput, h.WorkflowID, h.RunID, name, requestID, arguments)
	return PreparedUpdate[Out]{command: command}, nil
}

// RequestID returns the retained key for this submission.
func (p PreparedUpdate[Out]) RequestID() string { return p.command.RequestID }

// Offload stores the encoded input in the original Server's external payload
// storage and returns a copy with the same request key. Call it before the
// first Submit and save the returned preparation for all submission retries.
// The Server manages the lifetime of uploaded objects that remain unattached.
func (p PreparedUpdate[Out]) Offload(ctx context.Context, c *Client) (PreparedUpdate[Out], error) {
	command, err := p.command.offload(ctx, c)
	return PreparedUpdate[Out]{command: command}, err
}

// Submit sends the prepared input to the original Server and namespace.
func (p PreparedUpdate[Out]) Submit(ctx context.Context, c *Client) (*UpdateHandle[Out], error) {
	if err := p.command.checkClient(ctx, c); err != nil {
		return nil, err
	}
	command := p.command
	return submitUpdate[Out](ctx, c, command.WorkflowID, command.RunID, command.Name, command.RequestID, command.Input)
}

// MarshalJSON encodes the prepared request for storage.
func (p PreparedUpdate[Out]) MarshalJSON() ([]byte, error) { return p.command.marshal() }

// UnmarshalJSON restores a prepared update without encoding the input. Use the
// result type of the update that created the saved request.
func (p *PreparedUpdate[Out]) UnmarshalJSON(raw []byte) error {
	command, err := readPreparedCommand(raw, "update", payload.UpdateInput, validUpdateRequestID)
	if err != nil {
		return err
	}
	p.command = command
	return nil
}

// UpdateHandle identifies an admitted update. It can read its outcome after
// the update moves to a successor run.
type UpdateHandle[Out any] struct {
	WorkflowID string
	RunID      string
	UpdateID   string
	RequestID  string
	Retained   bool
	client     *Client
	completed  *payloadEnvelope
}

// UpdateRequestError preserves the submission identity when requesting an
// update returns an error.
type UpdateRequestError struct {
	RequestID string
	cause     error
}

func (err *UpdateRequestError) Error() string { return err.cause.Error() }
func (err *UpdateRequestError) Unwrap() error { return err.cause }

// UpdateFailedError identifies an admitted update that failed. FailureMessage
// contains application text supplied by the Server.
type UpdateFailedError struct {
	WorkflowID     string
	UpdateID       string
	FailureID      string
	FailureMessage string
}

// Error reports the outcome without rendering the application message.
func (err *UpdateFailedError) Error() string { return "workflow update failed" }

// UpdateRejectedError reports an update that was never delivered to the
// workflow. The workflow's validator rejected its input, or the Server
// refused it because the update is unknown, the run has closed or the
// arguments don't match the update's contract. The Server records the
// rejection in the run's history under UpdateID.
//
// StartUpdate and PreparedUpdate.Submit return it inside an
// *UpdateRequestError, so the request ID stays available. It wraps the
// Server's refusal, so errors.As with *Error still finds the reason code
// and HTTP status. Message holds the validator's text, which can come from
// the application; Error doesn't render it.
type UpdateRejectedError struct {
	// WorkflowID and RunID identify the run that recorded the rejection.
	WorkflowID string
	RunID      string
	// UpdateID identifies the rejected update in the run's history. It is
	// empty when the Server's refusal names none.
	UpdateID string
	// Reason is the Server's rejection reason, such as
	// update_validator_rejected, unknown_update, run_not_active or
	// invalid_update_arguments.
	Reason string
	// Message is the validator's rejection message or the Server's
	// explanation.
	Message string
	// ValidationErrors maps each invalid argument to its messages when the
	// Server reports them.
	ValidationErrors map[string][]string
	cause            error
}

// Error reports the reason without rendering the rejection message.
func (err *UpdateRejectedError) Error() string {
	if err.Reason == "" {
		return "workflow update rejected"
	}
	return "workflow update rejected: " + err.Reason
}

// Unwrap returns the Server's refusal.
func (err *UpdateRejectedError) Unwrap() error { return err.cause }

type updateReceipt struct {
	WorkflowID     string           `json:"workflow_id"`
	RunID          string           `json:"run_id"`
	RequestedRunID string           `json:"requested_run_id"`
	UpdateID       string           `json:"update_id"`
	Name           string           `json:"update_name"`
	Status         string           `json:"update_status"`
	RequestID      string           `json:"request_id"`
	Retained       bool             `json:"retained"`
	Result         *payloadEnvelope `json:"result_envelope"`
	FailureID      string           `json:"failure_id"`
	FailureMessage string           `json:"failure_message"`
	Reason         string           `json:"rejection_reason"`
	Message        string           `json:"message"`
	Errors         json.RawMessage  `json:"validation_errors"`
}

// DecodeRefusal recognizes the terminal failure receipt returned with HTTP
// 422 and the rejection receipt returned with HTTP 404, 409 or 422. Other
// refusals still follow the normal transport error path.
func (r *updateReceipt) DecodeRefusal(status int, data []byte) {
	var receipt updateReceipt
	if json.Unmarshal(data, &receipt) != nil {
		return
	}
	switch {
	case receipt.Status == "failed" && status == http.StatusUnprocessableEntity,
		receipt.Status == "rejected" && (status == http.StatusNotFound || status == http.StatusConflict || status == http.StatusUnprocessableEntity):
		*r = receipt
	}
}

func (c *Client) requestUpdate(ctx context.Context, operation, method, path string, body any, receipt *updateReceipt) error {
	err := c.request(ctx, operation, method, path, body, receipt)
	var refusal *Error
	if err == nil || !errors.As(err, &refusal) {
		return err
	}
	switch receipt.Status {
	case "failed":
		if refusal.StatusCode == http.StatusUnprocessableEntity {
			return nil
		}
	case "rejected":
		return receipt.rejection(err)
	}
	return err
}

func (r updateReceipt) rejection(cause error) *UpdateRejectedError {
	var fields map[string][]string
	if json.Unmarshal(r.Errors, &fields) != nil || len(fields) == 0 {
		fields = nil
	}
	reason := r.Reason
	var refusal *Error
	if reason == "" && errors.As(cause, &refusal) {
		reason = refusal.Code
	}
	return &UpdateRejectedError{
		WorkflowID: r.WorkflowID, RunID: r.RunID, UpdateID: r.UpdateID, Reason: reason,
		Message: r.Message, ValidationErrors: fields, cause: cause,
	}
}

// StartUpdate submits typed input to a named handler on the selected run and
// waits for admission. Result reads the admitted update without resubmission.
func StartUpdate[In, Out, RunOut any](ctx context.Context, h *Handle[RunOut], ref durableworkflow.UpdateRef[In, Out], input In, options UpdateOptions) (*UpdateHandle[Out], error) {
	name, err := updateTarget(h, ref)
	if err != nil {
		return nil, err
	}
	requestID, err := updateRequestID(options)
	if err != nil {
		return nil, err
	}
	if h.client.payloadCodec.Protector != nil {
		return nil, ErrPreparedCommandRequired
	}
	arguments, err := h.client.encodeArguments(payload.UpdateInput, []any{input})
	if err != nil {
		return nil, err
	}
	return submitUpdate[Out](ctx, h.client, h.WorkflowID, h.RunID, name, requestID, arguments)
}

func updateTarget[In, Out, RunOut any](h *Handle[RunOut], ref durableworkflow.UpdateRef[In, Out]) (string, error) {
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return "", errors.New("start update requires a selected workflow run")
	}
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) {
		return "", errors.New("update name must be a valid UTF-8 wire name")
	}
	return name, nil
}

func updateRequestID(options UpdateOptions) (string, error) {
	requestID := options.RequestID
	if requestID == "" {
		requestID = "sdk-go-update-" + rand.Text()
	}
	if !validUpdateRequestID(requestID) {
		return "", errors.New("update request ID must be a non-reserved UTF-8 identifier of at most 255 characters")
	}
	return requestID, nil
}

func validUpdateRequestID(requestID string) bool {
	trimmed := strings.TrimSpace(requestID)
	return utf8.ValidString(requestID) && utf8.RuneCountInString(requestID) <= 255 && trimmed != "" &&
		!strings.HasPrefix(strings.ToLower(trimmed), "dw-bridge:")
}

func submitUpdate[Out any](ctx context.Context, c *Client, workflowID, runID, name, requestID string, arguments payloadEnvelope) (*UpdateHandle[Out], error) {
	const operation = "start workflow update"
	body := struct {
		RequestID string              `json:"request_id"`
		Input     payloadEnvelope     `json:"input"`
		Trace     *tracewire.Envelope `json:"observability_context,omitempty"`
	}{RequestID: requestID, Input: arguments, Trace: c.traceContext(ctx, "update")}
	if err := c.offloadInputs(ctx, operation, &body, &body.Input); err != nil {
		return nil, &UpdateRequestError{RequestID: requestID, cause: err}
	}
	path := "/api/workflows/" + url.PathEscape(workflowID) + "/runs/" + url.PathEscape(runID) +
		"/update/" + url.PathEscape(name)
	var receipt updateReceipt
	if err := c.requestUpdate(ctx, operation, http.MethodPost, path, body, &receipt); err != nil {
		var rejected *UpdateRejectedError
		if errors.As(err, &rejected) && (rejected.WorkflowID != workflowID || rejected.UpdateID == "") {
			err = &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_update_receipt"}
		}
		return nil, &UpdateRequestError{RequestID: requestID, cause: err}
	}
	target := receipt.RequestedRunID
	if target == "" {
		target = receipt.RunID
	}
	if receipt.WorkflowID != workflowID || target != runID || receipt.RunID == "" ||
		receipt.UpdateID == "" || receipt.Name != name ||
		(receipt.RequestID != "" && receipt.RequestID != requestID) {
		return nil, &UpdateRequestError{RequestID: requestID, cause: &Error{
			Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_update_receipt",
		}}
	}
	completed, err := updateOutput(c, operation, receipt)
	if err != nil {
		return nil, &UpdateRequestError{RequestID: requestID, cause: err}
	}
	return &UpdateHandle[Out]{
		WorkflowID: receipt.WorkflowID, RunID: receipt.RunID, UpdateID: receipt.UpdateID,
		RequestID: requestID, Retained: receipt.Retained, client: c, completed: completed,
	}, nil
}

// Result waits for the admitted update's typed result until ctx ends. It
// reports when the Server lacks the read-only outcome capability. Like
// [Handle.Result], it outlasts an outage of the Server.
func (h *UpdateHandle[Out]) Result(ctx context.Context) (_ Out, err error) {
	const operation = "read workflow update"
	var zero Out
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.UpdateID == "" {
		return zero, errors.New("read update requires an admitted update handle")
	}
	if h.completed != nil {
		return h.decodeResult(ctx, operation, h.completed)
	}
	defer func() {
		if cause := ctx.Err(); cause != nil && errors.Is(err, cause) {
			ended := wrapError(h.client.http, operation, "request_ended", err)
			var failed *Error
			if errors.As(err, &failed) {
				ended.Detail = failed.Detail
			}
			err = ended
		}
	}()
	reads := newWaitingReads(h.client, fmt.Sprintf("update %q of workflow %q", h.UpdateID, h.WorkflowID))
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/updates/" + url.PathEscape(h.UpdateID)
	ticker := time.NewTicker(250 * time.Millisecond)
	defer ticker.Stop()
	for {
		var response updateReceipt
		err := reads.do(ctx, func(ctx context.Context) error {
			return h.client.requestUpdate(ctx, operation, http.MethodGet, path, nil, &response)
		})
		if err != nil {
			var rejected *UpdateRejectedError
			if errors.As(err, &rejected) && (rejected.WorkflowID != h.WorkflowID || rejected.UpdateID != h.UpdateID) {
				err = &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_update_receipt"}
			}
			return zero, err
		}
		if response.WorkflowID != h.WorkflowID || response.UpdateID != h.UpdateID || response.RunID == "" {
			return zero, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_update_receipt"}
		}
		output, err := updateOutput(h.client, operation, response)
		if err != nil {
			return zero, err
		}
		if output != nil {
			return h.decodeResult(ctx, operation, output)
		}
		select {
		case <-ctx.Done():
			return zero, ctx.Err()
		case <-ticker.C:
		}
	}
}

func (h *UpdateHandle[Out]) decodeResult(ctx context.Context, operation string, output *payloadEnvelope) (Out, error) {
	var result Out
	err := h.client.decodeOutput(ctx, operation, payload.UpdateResult, "", output, &result)
	return result, err
}

func updateOutput(client *Client, operation string, receipt updateReceipt) (*payloadEnvelope, error) {
	switch receipt.Status {
	case "accepted":
		if receipt.Result == nil {
			return nil, nil
		}
	case "completed":
		if receipt.Result != nil {
			return receipt.Result, nil
		}
	case "failed":
		if receipt.Result == nil && receipt.FailureID != "" && receipt.FailureMessage != "" {
			return nil, &UpdateFailedError{
				WorkflowID: receipt.WorkflowID, UpdateID: receipt.UpdateID,
				FailureID: receipt.FailureID, FailureMessage: receipt.FailureMessage,
			}
		}
	}
	return nil, &Error{Operation: operation, Endpoint: client.http.Endpoint(), Code: "invalid_update_receipt"}
}
