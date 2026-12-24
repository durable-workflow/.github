package client

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"reflect"
	"regexp"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/payload"
)

var workflowIDPattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

// StartOptions identifies the new execution and the task queue that serves
// it, and sets the policies and metadata the Server records when it starts
// the run. Zero fields are not sent, so the Server's defaults apply.
type StartOptions struct {
	WorkflowID string
	TaskQueue  string
	// DuplicatePolicy decides what happens when WorkflowID already has a
	// run. Empty leaves it to the Server, which uses DuplicatePolicyFail.
	DuplicatePolicy DuplicatePolicy
	// ExecutionTimeout bounds the whole workflow execution, across every
	// run including continue-as-new successors. RunTimeout bounds the run
	// this call starts. The Server enforces both: a run past its deadline
	// closes as failed with closed reason timed_out. Each must be whole
	// seconds from one second to 3153600000 seconds. Zero leaves the
	// timeout unset. A namespace maximum, when one is configured, supplies
	// an unset timeout and lowers a larger one.
	ExecutionTimeout time.Duration
	RunTimeout       time.Duration
	// TimeoutCleanup reserves cleanup time before the run's hard timeout.
	// When the earlier of ExecutionTimeout and RunTimeout is this close, the
	// Server asks the workflow to cancel cooperatively: its waits return a
	// *workflow.CancellationError with Cause workflow.CancellationTimeout and
	// a CleanupDeadline at the hard timeout. The run closes timed out when
	// the workflow returns, or at the hard timeout. It must be whole seconds
	// from one second to 86400 seconds and shorter than each timeout that is
	// set, and the Server needs an execution or run timeout to reserve it
	// from. The Server refuses the start with timeout_cleanup_not_supported
	// unless a live worker that runs workflows polls the task queue.
	TimeoutCleanup time.Duration
	// Memo is recorded with the run and returned by describe and list
	// calls, but is not indexed. Values are JSON-encoded. The Server takes
	// at most 100 entries whose keys are 1 to 64 ASCII letters, digits or
	// ._:- and not integers, and refuses others with
	// workflow_memo_validation_failed. A nil value is dropped.
	Memo map[string]any
	// SearchAttributes are indexed with the run so visibility queries can
	// find it. Keys start with a letter and contain only letters, digits
	// and underscores. A value must be a scalar, or a list of strings for a
	// keyword_list attribute, and must match the attribute's registered
	// type. The Server refuses others with validation_failed.
	SearchAttributes map[string]any
}

// DuplicatePolicy decides what Start does when the workflow ID already has a
// run. Neither policy replaces a run or reuses a closed one.
type DuplicatePolicy string

const (
	// DuplicatePolicyFail refuses the start with instance_already_started
	// when the workflow ID already has a run, open or closed. It is the
	// Server's default.
	DuplicatePolicyFail DuplicatePolicy = "fail"
	// DuplicatePolicyUseExisting returns the open run when the workflow ID
	// has one, with StartOutcomeReturnedExistingActive. That run keeps its
	// input, timeouts, memo and search attributes. A closed run is still
	// refused with instance_already_started.
	DuplicatePolicyUseExisting DuplicatePolicy = "use-existing"
)

// Handle identifies a selected run whose successful result has type Out.
type Handle[Out any] struct {
	// WorkflowID is the external workflow instance ID.
	WorkflowID string
	// RunID identifies the selected run.
	RunID string
	// StartOutcome reports how Start or SignalWithStart selected the run:
	// StartOutcomeStartedNew for a new run, or
	// StartOutcomeReturnedExistingActive for an open run that
	// DuplicatePolicyUseExisting returned. It is empty on a handle from
	// SelectRun or SelectWorkflow, or when the Server reported no outcome.
	StartOutcome string
	client       *Client
}

// maxWorkflowTimeout is the Server's largest start timeout, in seconds.
const maxWorkflowTimeout = 3_153_600_000

// maxTimeoutCleanup is the Server's largest timeout cleanup allowance, in
// seconds.
const maxTimeoutCleanup = 86_400

// startFields are the optional start request fields that StartOptions set.
type startFields struct {
	DuplicatePolicy  DuplicatePolicy `json:"duplicate_policy,omitempty"`
	ExecutionTimeout int64           `json:"execution_timeout_seconds,omitempty"`
	RunTimeout       int64           `json:"run_timeout_seconds,omitempty"`
	TimeoutCleanup   int64           `json:"timeout_cleanup_seconds,omitempty"`
	Memo             map[string]any  `json:"memo,omitempty"`
	SearchAttributes map[string]any  `json:"search_attributes,omitempty"`
}

// fields checks the optional start fields and returns their request form.
func (options StartOptions) fields() (startFields, error) {
	switch options.DuplicatePolicy {
	case "", DuplicatePolicyFail, DuplicatePolicyUseExisting:
	default:
		return startFields{}, errors.New("duplicate policy must be fail or use-existing")
	}
	fields := startFields{DuplicatePolicy: options.DuplicatePolicy}
	for _, timeout := range []struct {
		duration time.Duration
		seconds  *int64
	}{{options.ExecutionTimeout, &fields.ExecutionTimeout}, {options.RunTimeout, &fields.RunTimeout}} {
		if timeout.duration == 0 {
			continue
		}
		if timeout.duration < time.Second || timeout.duration%time.Second != 0 || timeout.duration/time.Second > maxWorkflowTimeout {
			return startFields{}, errors.New("workflow timeouts must be whole seconds from 1 to 3153600000")
		}
		*timeout.seconds = int64(timeout.duration / time.Second)
	}
	if cleanup := options.TimeoutCleanup; cleanup != 0 {
		if cleanup < time.Second || cleanup%time.Second != 0 || cleanup/time.Second > maxTimeoutCleanup {
			return startFields{}, errors.New("timeout cleanup must be whole seconds from 1 to 86400")
		}
		fields.TimeoutCleanup = int64(cleanup / time.Second)
		for _, timeout := range []int64{fields.ExecutionTimeout, fields.RunTimeout} {
			if timeout != 0 && fields.TimeoutCleanup >= timeout {
				return startFields{}, errors.New("timeout cleanup must be shorter than each workflow timeout")
			}
		}
	}
	if len(options.Memo) != 0 {
		fields.Memo = options.Memo
	}
	if len(options.SearchAttributes) != 0 {
		fields.SearchAttributes = options.SearchAttributes
	}
	return fields, nil
}

type payloadEnvelope struct {
	Codec           string           `json:"codec"`
	Blob            string           `json:"blob,omitempty"`
	External        *json.RawMessage `json:"external_payload,omitempty"`
	ExternalStorage *struct{}        `json:"external_storage,omitempty"`
	reference       transport.ExternalPayloadReference
	referenceError  error
}

func (e *payloadEnvelope) UnmarshalJSON(raw []byte) error {
	type wire payloadEnvelope
	var decoded wire
	if err := json.Unmarshal(raw, &decoded); err != nil {
		return err
	}
	if decoded.External != nil {
		decoded.reference, decoded.referenceError = transport.ParseExternalPayloadEnvelope(raw)
	}
	*e = payloadEnvelope(decoded)
	return nil
}

// Start starts a typed workflow with one input struct. Refusals are *Error
// values whose Code is the Server's reason, for example
// instance_already_started when the workflow ID already has a run that
// options.DuplicatePolicy doesn't return, workflow_memo_validation_failed for
// a memo the Server refuses, or validation_failed for invalid search
// attributes.
func Start[In, Out any](ctx context.Context, c *Client, ref durableworkflow.WorkflowRef[In, Out], options StartOptions, input In) (*Handle[Out], error) {
	if reflect.TypeFor[In]().Kind() != reflect.Struct {
		return nil, errors.New("workflow input type must be a struct")
	}
	return start[Out](ctx, c, ref.Name(), options, []any{input})
}

// StartNamed starts a workflow by its wire name with positional arguments.
// It is intended for workflows whose definition lives outside the Go SDK.
// It reports refusals as Start does.
func (c *Client) StartNamed(ctx context.Context, name string, options StartOptions, arguments ...any) (*Handle[any], error) {
	if arguments == nil {
		arguments = []any{}
	}
	return start[any](ctx, c, name, options, arguments)
}

// SelectRun binds the exact workflow and run IDs returned by the Server to c.
// It makes no request. Use the same Server and namespace that supplied the IDs.
func SelectRun[Out any](c *Client, workflowID, runID string) (*Handle[Out], error) {
	const operation = "select workflow run"
	if c == nil || c.http == nil {
		return nil, errors.New("select workflow run requires a configured client")
	}
	if !workflowIDPattern.MatchString(workflowID) || runID == "" || runID == "." || runID == ".." {
		return nil, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	return &Handle[Out]{WorkflowID: workflowID, RunID: runID, client: c}, nil
}

func start[Out any](ctx context.Context, c *Client, name string, options StartOptions, arguments []any) (*Handle[Out], error) {
	if c == nil || c.http == nil {
		return nil, errors.New("start workflow requires a configured client")
	}
	name = names.TrimWire(name)
	if !names.Valid(name) {
		return nil, errors.New("workflow type must be a UTF-8 wire name of 1 to 255 bytes")
	}
	if !workflowIDPattern.MatchString(options.WorkflowID) {
		return nil, errors.New("workflow ID must use 1 to 128 ASCII letters, digits, or ._:-")
	}
	options.TaskQueue = names.TrimWire(options.TaskQueue)
	if !names.Valid(options.TaskQueue) {
		return nil, errors.New("task queue must be a UTF-8 name of 1 to 255 bytes")
	}
	fields, err := options.fields()
	if err != nil {
		return nil, err
	}
	input, err := c.encodeArguments(payload.WorkflowInput, arguments)
	if err != nil {
		return nil, err
	}
	body := struct {
		WorkflowID   string              `json:"workflow_id"`
		WorkflowType string              `json:"workflow_type"`
		TaskQueue    string              `json:"task_queue"`
		Input        payloadEnvelope     `json:"input"`
		Trace        *tracewire.Envelope `json:"observability_context,omitempty"`
		startFields
	}{
		WorkflowID:   options.WorkflowID,
		WorkflowType: name,
		TaskQueue:    options.TaskQueue,
		Input:        input,
		Trace:        c.traceContext(ctx, "start"),
		startFields:  fields,
	}
	if err := c.offloadInputs(ctx, "start workflow", &body, &body.Input); err != nil {
		return nil, err
	}

	var result struct {
		WorkflowID string `json:"workflow_id"`
		RunID      string `json:"run_id"`
		Outcome    string `json:"outcome"`
	}
	if err := c.request(ctx, "start workflow", http.MethodPost, "/api/workflows", body, &result); err != nil {
		return nil, err
	}
	if result.WorkflowID != options.WorkflowID || result.RunID == "" {
		return nil, &Error{Operation: "start workflow", Endpoint: c.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	switch result.Outcome {
	case "", StartOutcomeStartedNew:
	case StartOutcomeReturnedExistingActive:
		if options.DuplicatePolicy != DuplicatePolicyUseExisting {
			return nil, &Error{Operation: "start workflow", Endpoint: c.http.Endpoint(), Code: "invalid_start_outcome"}
		}
	default:
		return nil, &Error{Operation: "start workflow", Endpoint: c.http.Endpoint(), Code: "invalid_start_outcome"}
	}
	return &Handle[Out]{WorkflowID: result.WorkflowID, RunID: result.RunID, StartOutcome: result.Outcome, client: c}, nil
}

// Result waits for the selected run's result until ctx ends. A closed run
// with a different outcome is reported as an error.
//
// When no worker can take the run's next task, a warning says so after 5 and
// 30 seconds, and the error at the deadline of ctx repeats it.
//
// Result outlasts an outage of the Server: a read without an answer, or with
// status 429, 502, 503 or 504, is repeated until ctx ends. When ctx has no
// deadline, Result gives up once the Server has been away for 5 minutes.
func (h *Handle[Out]) Result(ctx context.Context) (Out, error) {
	const operation = "read workflow result"
	var result Out
	if h == nil || h.client == nil || h.client.http == nil {
		return result, errors.New("read workflow result requires a configured handle")
	}
	if !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return result, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID)
	waiting := newWaitingRun(ctx, h.client, h.WorkflowID, path)
	reads := newWaitingReads(h.client, fmt.Sprintf("workflow %q", h.WorkflowID))
	ended := func(err *Error) error {
		if errors.Is(ctx.Err(), context.DeadlineExceeded) && waiting.missing != "" && !reads.away {
			err.Detail = waiting.missing
		}
		return err
	}
	var delay time.Duration
	for {
		var response struct {
			Status       string           `json:"status"`
			ClosedReason string           `json:"closed_reason"`
			Output       *payloadEnvelope `json:"output_envelope"`
			Failure      json.RawMessage  `json:"failure"`
			StopReason   string           `json:"stop_reason"`
			Cleanup      *struct {
				Type    string `json:"type"`
				Message string `json:"message"`
			} `json:"cleanup_failure"`
		}
		err := reads.do(ctx, func(ctx context.Context) error {
			return h.client.request(ctx, operation, http.MethodGet, path, nil, &response)
		})
		if err != nil {
			var failed *Error
			if errors.As(err, &failed) {
				return result, ended(failed)
			}
			return result, err
		}
		switch response.Status {
		case "completed":
			err := h.client.decodeOutput(ctx, operation, payload.WorkflowResult, response.ClosedReason, response.Output, &result)
			return result, err
		case "failed", "cancelled", "terminated":
			// The reason that the caller gave, or the error of the workflow.
			detail := cmp.Or(failureMessage(response.Failure), response.StopReason)
			if failed := response.Cleanup; failed != nil {
				text := "the cleanup failed: " + failed.Message
				if failed.Type != "" {
					text = "the cleanup failed: " + failed.Type + ": " + failed.Message
				}
				if detail != "" {
					text = detail + " (" + text + ")"
				}
				detail = text
			}
			return result, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: response.Status, Detail: detail}
		case "pending", "running", "waiting":
			// The run can still produce a result.
		default:
			return result, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_execution_status"}
		}
		waiting.check(ctx)
		delay = resultPollDelay(delay)
		select {
		case <-ctx.Done():
			return result, ended(wrapError(h.client.http, operation, "request_ended", ctx.Err()))
		case <-time.After(waiting.delay(delay)):
		}
	}
}

// failureMessage reads the message of a closed run's failure, if it has one.
func failureMessage(raw json.RawMessage) string {
	var failure struct {
		Message string `json:"message"`
	}
	if json.Unmarshal(raw, &failure) != nil {
		return ""
	}
	return failure.Message
}

func (c *Client) decodeOutput(ctx context.Context, operation string, boundary payload.Boundary, closedReason string, output *payloadEnvelope, result any) error {
	failure := &Error{Operation: operation, Endpoint: c.http.Endpoint()}
	switch {
	case closedReason == "continued":
		failure.Code = "continued_as_new"
	case output == nil:
		failure.Code = "workflow_output_unavailable"
	case output.ExternalStorage != nil:
		failure.Code = "external_payload_unsupported"
	case output.referenceError != nil:
		return wrapError(c.http, operation, "external_payload_unsupported", output.referenceError)
	case output.Codec != "avro":
		failure.Code = "unsupported_payload_codec"
	default:
		blob := output.Blob
		if output.External != nil {
			var data []byte
			reads := newWaitingReads(c, operation)
			reads.limit = outageLimit // a large result takes its time
			err := reads.do(ctx, func(ctx context.Context) (err error) {
				data, err = c.fetchExternalPayload(ctx, output.reference)
				return err
			})
			if err != nil {
				return err
			}
			blob = string(data)
		}
		return c.decodePayload(operation, "invalid_workflow_output", boundary, blob, result)
	}
	return failure
}

func (c *Client) fetchExternalPayload(ctx context.Context, reference transport.ExternalPayloadReference) ([]byte, error) {
	var discovery struct {
		WorkerProtocol struct {
			ServerCapabilities struct {
				ExternalPayload transport.ExternalPayloadTransport `json:"runtime_external_payload_transport"`
			} `json:"server_capabilities"`
		} `json:"worker_protocol"`
	}
	if err := c.request(ctx, "discover external payload transport", http.MethodGet, "/api/cluster/info", nil, &discovery); err != nil {
		return nil, err
	}
	data, err := c.http.FetchExternalPayload(ctx, discovery.WorkerProtocol.ServerCapabilities.ExternalPayload, reference)
	return data, clientError(err)
}
