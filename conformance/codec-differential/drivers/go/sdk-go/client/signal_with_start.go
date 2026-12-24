package client

import (
	"context"
	"crypto/rand"
	"errors"
	"net/http"
	"net/url"
	"reflect"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/payload"
)

// OpenRunPolicy decides what SignalWithStart does when the workflow already
// has an open run.
type OpenRunPolicy string

const (
	// OpenRunUseExisting signals the open run, including the newest run
	// after a continue-as-new. Its input, deadlines and history don't
	// change. It is the default.
	OpenRunUseExisting OpenRunPolicy = "use-existing"
	// OpenRunFail refuses the request with instance_already_started.
	OpenRunFail OpenRunPolicy = "fail"
)

// ClosedRunPolicy decides what SignalWithStart does when the workflow's
// current run has closed.
type ClosedRunPolicy string

const (
	// ClosedRunReject refuses the request with run_not_active, so a closed
	// workflow is never reopened silently. It is the default.
	ClosedRunReject ClosedRunPolicy = "reject"
	// ClosedRunStartNew starts a new run with this request's input after the
	// closed one. The closed run keeps its outcome and history.
	ClosedRunStartNew ClosedRunPolicy = "start_new_run"
)

// SignalWithStartOptions configures SignalWithStart. The embedded
// StartOptions name the workflow and the task queue of a new run. A reused
// open run must be on that task queue. Their timeouts, memo and search
// attributes apply only to a run this call starts; a reused run keeps its
// own. StartOptions.DuplicatePolicy, when set, must agree with
// OpenRunPolicy: DuplicatePolicyFail is OpenRunFail and
// DuplicatePolicyUseExisting is OpenRunUseExisting.
type SignalWithStartOptions struct {
	StartOptions
	// OpenRunPolicy defaults to StartOptions.DuplicatePolicy, or to
	// OpenRunUseExisting when neither is set.
	OpenRunPolicy OpenRunPolicy
	// ClosedRunPolicy defaults to ClosedRunReject.
	ClosedRunPolicy ClosedRunPolicy
	// RequestID is the signal's command key. A retry with the same key,
	// signal, input and workflow type returns the original receipt with
	// Retained set and starts nothing, even after the run has closed. When
	// it is empty, SignalWithStart generates a key for this call and returns
	// it in the receipt. With payload protection, supply no key: a retry
	// would encrypt the input again and no longer match the original.
	RequestID string
}

// SignalWithStartReceipt describes the run that received the signal.
type SignalWithStartReceipt struct {
	// CommandID identifies the admitted signal command.
	CommandID string
	// RequestID is the signal's command key.
	RequestID string
	// Retained reports that the Server returned the original receipt for an
	// earlier request with the same key.
	Retained bool
	// StartOutcome is started_new when the request started a run and
	// returned_existing_active when it signalled an open run.
	StartOutcome string
	// ClosedRunID names the closed run that ClosedRunStartNew replaced.
	ClosedRunID string
}

// Start outcomes reported in SignalWithStartReceipt.StartOutcome.
const (
	StartOutcomeStartedNew             = "started_new"
	StartOutcomeReturnedExistingActive = "returned_existing_active"
)

// SignalWithStart starts the workflow, or reuses its open run, and admits one
// signal on that run in a single Server transaction. Unlike Start followed by
// Signal, the run can't close in between, and a refusal starts and signals
// nothing. The handle selects the run that received the signal.
//
// Refusals are *Error values whose Code names the cause,
// for example instance_already_started under OpenRunFail, run_not_active
// for a closed run under ClosedRunReject, workflow_type_conflict,
// task_queue_conflict or unknown_signal.
func SignalWithStart[In, Out, SignalIn any](ctx context.Context, c *Client, ref durableworkflow.WorkflowRef[In, Out], options SignalWithStartOptions, input In, signal durableworkflow.SignalRef[SignalIn], signalInput SignalIn) (*Handle[Out], SignalWithStartReceipt, error) {
	const operation = "signal with start"
	if c == nil || c.http == nil {
		return nil, SignalWithStartReceipt{}, errors.New("signal with start requires a configured client")
	}
	if reflect.TypeFor[In]().Kind() != reflect.Struct || reflect.TypeFor[SignalIn]().Kind() != reflect.Struct {
		return nil, SignalWithStartReceipt{}, errors.New("workflow and signal inputs must be structs")
	}
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) {
		return nil, SignalWithStartReceipt{}, errors.New("workflow type must be a UTF-8 wire name of 1 to 255 bytes")
	}
	signalName := names.TrimWire(signal.Name())
	if !names.Valid(signalName) {
		return nil, SignalWithStartReceipt{}, errors.New("signal name must be a UTF-8 wire name of 1 to 255 bytes")
	}
	if !workflowIDPattern.MatchString(options.WorkflowID) {
		return nil, SignalWithStartReceipt{}, errors.New("workflow ID must use 1 to 128 ASCII letters, digits, or ._:-")
	}
	options.TaskQueue = names.TrimWire(options.TaskQueue)
	if !names.Valid(options.TaskQueue) {
		return nil, SignalWithStartReceipt{}, errors.New("task queue must be a UTF-8 name of 1 to 255 bytes")
	}
	fields, err := options.fields()
	if err != nil {
		return nil, SignalWithStartReceipt{}, err
	}
	switch options.OpenRunPolicy {
	case "":
		options.OpenRunPolicy = OpenRunUseExisting
		if fields.DuplicatePolicy != "" {
			options.OpenRunPolicy = OpenRunPolicy(fields.DuplicatePolicy)
		}
	case OpenRunUseExisting, OpenRunFail:
		if fields.DuplicatePolicy != "" && OpenRunPolicy(fields.DuplicatePolicy) != options.OpenRunPolicy {
			return nil, SignalWithStartReceipt{}, errors.New("duplicate policy and open-run policy disagree")
		}
	default:
		return nil, SignalWithStartReceipt{}, errors.New("open-run policy must be use-existing or fail")
	}
	// The request names the policy once, as duplicate_policy.
	fields.DuplicatePolicy = ""
	switch options.ClosedRunPolicy {
	case "":
		options.ClosedRunPolicy = ClosedRunReject
	case ClosedRunReject, ClosedRunStartNew:
	default:
		return nil, SignalWithStartReceipt{}, errors.New("closed-run policy must be reject or start_new_run")
	}
	requestID := options.RequestID
	if requestID != "" && c.payloadCodec.Protector != nil {
		return nil, SignalWithStartReceipt{}, ErrPreparedCommandRequired
	}
	if requestID == "" {
		requestID = "sdk-go-signal-with-start-" + rand.Text()
	}
	if !validSignalRequestID(requestID) {
		return nil, SignalWithStartReceipt{}, errors.New("signal request ID must be a non-reserved UTF-8 identifier of at most 255 characters")
	}
	startInput, err := c.encodeArguments(payload.WorkflowInput, []any{input})
	if err != nil {
		return nil, SignalWithStartReceipt{}, err
	}
	signalArguments, err := c.encodeArguments(payload.SignalInput, []any{signalInput})
	if err != nil {
		return nil, SignalWithStartReceipt{}, err
	}
	body := struct {
		WorkflowType    string              `json:"workflow_type"`
		TaskQueue       string              `json:"task_queue"`
		Input           payloadEnvelope     `json:"input"`
		SignalInput     payloadEnvelope     `json:"signal_input"`
		RequestID       string              `json:"request_id"`
		DuplicatePolicy OpenRunPolicy       `json:"duplicate_policy"`
		ClosedRunPolicy ClosedRunPolicy     `json:"closed_run_policy"`
		Trace           *tracewire.Envelope `json:"observability_context,omitempty"`
		startFields
	}{
		WorkflowType: name, TaskQueue: options.TaskQueue, Input: startInput, SignalInput: signalArguments,
		RequestID: requestID, DuplicatePolicy: options.OpenRunPolicy, ClosedRunPolicy: options.ClosedRunPolicy,
		Trace: c.traceContext(ctx, "signal_with_start"), startFields: fields,
	}
	if err := c.offloadInputs(ctx, operation, &body, &body.Input, &body.SignalInput); err != nil {
		return nil, SignalWithStartReceipt{}, err
	}
	var receipt struct {
		WorkflowID     string `json:"workflow_id"`
		RunID          string `json:"run_id"`
		SignalName     string `json:"signal_name"`
		CommandID      string `json:"command_id"`
		RequestID      string `json:"request_id"`
		Retained       bool   `json:"retained"`
		IntentVerified bool   `json:"intent_verified"`
		StartOutcome   string `json:"start_outcome"`
		ClosedRunID    string `json:"closed_run_id"`
	}
	path := "/api/workflows/" + url.PathEscape(options.WorkflowID) + "/signal-with-start/" + url.PathEscape(signalName)
	if err := c.request(ctx, operation, http.MethodPost, path, body, &receipt); err != nil {
		return nil, SignalWithStartReceipt{}, err
	}
	if receipt.WorkflowID != options.WorkflowID || receipt.RunID == "" || receipt.CommandID == "" ||
		receipt.SignalName != signalName || receipt.RequestID != requestID || !receipt.IntentVerified ||
		(receipt.StartOutcome != StartOutcomeStartedNew && receipt.StartOutcome != StartOutcomeReturnedExistingActive) ||
		(receipt.ClosedRunID != "" && receipt.StartOutcome != StartOutcomeStartedNew) {
		return nil, SignalWithStartReceipt{}, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_signal_with_start_receipt"}
	}
	return &Handle[Out]{WorkflowID: receipt.WorkflowID, RunID: receipt.RunID, StartOutcome: receipt.StartOutcome, client: c}, SignalWithStartReceipt{
		CommandID: receipt.CommandID, RequestID: receipt.RequestID, Retained: receipt.Retained,
		StartOutcome: receipt.StartOutcome, ClosedRunID: receipt.ClosedRunID,
	}, nil
}
