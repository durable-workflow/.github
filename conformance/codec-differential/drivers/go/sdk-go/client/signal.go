package client

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"reflect"
	"strings"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/payload"
)

// SignalReceipt identifies an admitted signal. Retained reports that the Server
// returned the original receipt for an earlier submission of the same request.
type SignalReceipt struct {
	CommandID string
	Retained  bool
}

// Signal submits one typed input to a signal on the selected run.
func Signal[In, Out any](ctx context.Context, h *Handle[Out], ref durableworkflow.SignalRef[In], input In) error {
	_, err := sendSignal(ctx, h, ref, input, "")
	return err
}

// SignalWithRequestID submits a typed signal with a caller-supplied command key.
// Reuse the key with the same selected run, signal and input after an uncertain
// outcome. A Server without command request keys receives no signal submission.
func SignalWithRequestID[In, Out any](ctx context.Context, h *Handle[Out], ref durableworkflow.SignalRef[In], input In, requestID string) (SignalReceipt, error) {
	if !validSignalRequestID(requestID) {
		return SignalReceipt{}, errors.New("signal request ID must be a non-reserved UTF-8 identifier of at most 255 characters")
	}
	return sendSignal(ctx, h, ref, input, requestID)
}

func validSignalRequestID(requestID string) bool {
	trimmed := strings.TrimSpace(requestID)
	return utf8.ValidString(requestID) && utf8.RuneCountInString(requestID) <= 255 && trimmed != "" &&
		!strings.HasPrefix(strings.ToLower(trimmed), "dw-bridge:") && !strings.HasPrefix(requestID, "workflow-signal:")
}

// PreparedSignal holds a keyed signal with its original encoded input. Save
// its JSON before submitting if the retry can cross a process boundary.
type PreparedSignal struct{ command preparedCommand }

// PrepareSignal validates the destination and encodes the input without
// submitting the signal.
func PrepareSignal[In, Out any](h *Handle[Out], ref durableworkflow.SignalRef[In], input In, requestID string) (PreparedSignal, error) {
	if !validSignalRequestID(requestID) {
		return PreparedSignal{}, errors.New("signal request ID must be a non-reserved UTF-8 identifier of at most 255 characters")
	}
	name, err := signalTarget(h, ref)
	if err != nil {
		return PreparedSignal{}, err
	}
	if !validPreparedRun(h.RunID) || !validPreparedName(name) || !validPreparedNamespace(h.client.http.Namespace()) {
		return PreparedSignal{}, errors.New("invalid prepared signal destination")
	}
	arguments, err := h.client.encodeArguments(payload.SignalInput, []any{input})
	if err != nil {
		return PreparedSignal{}, err
	}
	command := newPreparedCommand(h.client, "signal", payload.SignalInput, h.WorkflowID, h.RunID, name, requestID, arguments)
	return PreparedSignal{command: command}, nil
}

// RequestID returns the retained key for this submission.
func (p PreparedSignal) RequestID() string { return p.command.RequestID }

// Offload stores the encoded input in the original Server's external payload
// storage and returns a copy with the same request key. Call it before the
// first Submit and save the returned preparation for all submission retries.
// The Server manages the lifetime of uploaded objects that remain unattached.
func (p PreparedSignal) Offload(ctx context.Context, c *Client) (PreparedSignal, error) {
	command, err := p.command.offload(ctx, c)
	return PreparedSignal{command: command}, err
}

// Submit sends the prepared input to the original Server and namespace.
func (p PreparedSignal) Submit(ctx context.Context, c *Client) (SignalReceipt, error) {
	if err := p.command.checkClient(ctx, c); err != nil {
		return SignalReceipt{}, err
	}
	command := p.command
	return submitSignal(ctx, c, command.WorkflowID, command.RunID, command.Name, command.RequestID, command.Input)
}

// MarshalJSON encodes the prepared request for storage.
func (p PreparedSignal) MarshalJSON() ([]byte, error) { return p.command.marshal() }

// UnmarshalJSON restores a prepared signal without encoding the input.
func (p *PreparedSignal) UnmarshalJSON(raw []byte) error {
	command, err := readPreparedCommand(raw, "signal", payload.SignalInput, validSignalRequestID)
	if err != nil {
		return err
	}
	p.command = command
	return nil
}

func signalTarget[In, Out any](h *Handle[Out], ref durableworkflow.SignalRef[In]) (string, error) {
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return "", errors.New("signal requires a selected workflow run")
	}
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) || reflect.TypeFor[In]().Kind() != reflect.Struct {
		return "", errors.New("signal requires a valid wire name and one input struct")
	}
	if names.Reserved(name) {
		return "", errors.New("signal name " + name + " is reserved by the workflow runtime")
	}
	return name, nil
}

func sendSignal[In, Out any](ctx context.Context, h *Handle[Out], ref durableworkflow.SignalRef[In], input In, requestID string) (SignalReceipt, error) {
	name, err := signalTarget(h, ref)
	if err != nil {
		return SignalReceipt{}, err
	}
	if requestID != "" && h.client.payloadCodec.Protector != nil {
		return SignalReceipt{}, ErrPreparedCommandRequired
	}
	arguments, err := h.client.encodeArguments(payload.SignalInput, []any{input})
	if err != nil {
		return SignalReceipt{}, err
	}
	return submitSignal(ctx, h.client, h.WorkflowID, h.RunID, name, requestID, arguments)
}

func submitSignal(ctx context.Context, c *Client, workflowID, runID, name, requestID string, arguments payloadEnvelope) (SignalReceipt, error) {
	const operation = "signal workflow"
	request := struct {
		Input     payloadEnvelope     `json:"input"`
		RequestID string              `json:"request_id,omitempty"`
		Trace     *tracewire.Envelope `json:"observability_context,omitempty"`
	}{Input: arguments, RequestID: requestID, Trace: c.traceContext(ctx, "signal")}
	if err := c.offloadInputs(ctx, operation, &request, &request.Input); err != nil {
		return SignalReceipt{}, err
	}
	path := "/api/workflows/" + url.PathEscape(workflowID) + "/runs/" + url.PathEscape(runID) + "/signal/" + url.PathEscape(name)
	var receipt struct {
		CommandID      string `json:"command_id"`
		WorkflowID     string `json:"workflow_id"`
		RunID          string `json:"run_id"`
		SignalName     string `json:"signal_name"`
		RequestID      string `json:"request_id"`
		Retained       bool   `json:"retained"`
		IntentVerified bool   `json:"intent_verified"`
	}
	if err := c.request(ctx, operation, http.MethodPost, path, request, &receipt); err != nil {
		return SignalReceipt{}, err
	}
	if receipt.CommandID == "" || receipt.WorkflowID != workflowID || receipt.RunID != runID || receipt.SignalName != name ||
		(requestID != "" && (receipt.RequestID != requestID || !receipt.IntentVerified)) {
		return SignalReceipt{}, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_signal_receipt"}
	}
	return SignalReceipt{CommandID: receipt.CommandID, Retained: receipt.Retained}, nil
}
