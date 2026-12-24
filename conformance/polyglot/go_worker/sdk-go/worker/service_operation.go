package worker

import (
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"strings"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	payloadcodec "go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/workflow"
)

// serviceOperationCommand is Native's start_service_operation command
// (Server #1746, docs/design/native-authored-service-calls.md).
const (
	serviceOperationCommand = "start_service_operation"
	serviceOperationKind    = "service_operation"
	// nexusCancellationCapability lets the Server deliver a cooperative
	// cancellation at an open service call (call_kind service_operation).
	nexusCancellationCapability = "nexus_cooperative_cancellation"
)

// serviceOperationFields are the start_service_operation members. The
// task queue travels in workflowCommand.TaskQueue.
type serviceOperationFields struct {
	Endpoint             string          `json:"endpoint_name"`
	Service              string          `json:"service_name"`
	Operation            string          `json:"operation_name"`
	Request              *avroEnvelope   `json:"request_payload"`
	Namespace            string          `json:"namespace,omitempty"`
	Mode                 string          `json:"mode_override"`
	WaitFor              string          `json:"wait_for"`
	WaitTimeoutSeconds   *int64          `json:"wait_timeout_seconds,omitempty"`
	IdempotencyKey       string          `json:"idempotency_key,omitempty"`
	TargetWorkflowID     string          `json:"target_workflow_instance_id,omitempty"`
	TargetRunID          string          `json:"target_workflow_run_id,omitempty"`
	BusinessKey          string          `json:"business_key,omitempty"`
	DuplicateStartPolicy string          `json:"duplicate_start_policy,omitempty"`
	Labels               json.RawMessage `json:"labels,omitempty"`
	Memo                 json.RawMessage `json:"memo,omitempty"`
	SearchAttributes     json.RawMessage `json:"search_attributes,omitempty"`
	Metadata             json.RawMessage `json:"metadata,omitempty"`
}

// serviceCallEvent is the payload of ServiceCallStarted and of the
// terminal ServiceCallCompleted, ServiceCallFailed and ServiceCallCancelled
// events, all recorded at the command's sequence.
type serviceCallEvent struct {
	Sequence      int             `json:"sequence"`
	CallID        string          `json:"service_call_id"`
	Endpoint      string          `json:"endpoint_name"`
	Service       string          `json:"service_name"`
	Operation     string          `json:"operation_name"`
	Request       json.RawMessage `json:"request_payload"`
	Response      json.RawMessage `json:"response_payload"`
	Mode          string          `json:"operation_mode"`
	WaitFor       string          `json:"wait_for"`
	Status        string          `json:"status"`
	Outcome       string          `json:"outcome"`
	BindingKind   string          `json:"resolved_binding_kind"`
	LinkedID      string          `json:"linked_workflow_instance_id"`
	LinkedRun     string          `json:"linked_workflow_run_id"`
	ExceptionType string          `json:"exception_type"`
	Message       string          `json:"message"`
	ResumeOnAdmit *bool           `json:"workflow_resume_on_admission"`
	Surface       struct {
		CallID          string `json:"service_call_id"`
		Namespace       string `json:"namespace"`
		CallerNamespace string `json:"caller_namespace"`
	} `json:"service_call"`
}

// serviceCallStep is one recorded start_service_operation command. Native
// records the admission event in the completion that carries the command,
// and a waiting call's terminal event at the same sequence when it closes.
type serviceCallStep struct {
	sequence  int
	callID    string
	endpoint  string
	service   string
	operation string
	request   avro.Value
	namespace string
	caller    string
	mode      string
	waitFor   string
	// admittedAt is the admission event's sequence. A terminal admission
	// event is also the call's outcome.
	admittedAt     int
	outcome        workflowcontext.ServiceOperationOutcome
	result         avro.Value
	resultSequence int
}

func decodeServiceCallEvent(event historyEvent) (serviceCallEvent, error) {
	var payload serviceCallEvent
	if _, err := decodeHistoryJSON(event.Payload); err != nil {
		return payload, err
	}
	if json.Unmarshal(event.Payload, &payload) != nil || payload.Sequence < 1 || payload.CallID == "" ||
		payload.Endpoint == "" || payload.Service == "" || payload.Operation == "" || event.Recorded.IsZero() ||
		(payload.Surface.CallID != "" && payload.Surface.CallID != payload.CallID) {
		return payload, errors.New("invalid recorded service call event")
	}
	return payload, nil
}

// resumedAtAdmission is Native's serviceCallStartedEventIsVisible: a call
// that asked for acceptance, or runs async, resolves at ServiceCallStarted
// and receives no terminal event.
func (payload serviceCallEvent) resumedAtAdmission() bool {
	if payload.ResumeOnAdmit != nil {
		return *payload.ResumeOnAdmit
	}
	return strings.EqualFold(payload.WaitFor, "accepted") || strings.EqualFold(payload.Mode, "async")
}

func recordedServiceCall(ctx context.Context, event historyEvent, reader replayPayloadReader) (replayStep, error) {
	payload, err := decodeServiceCallEvent(event)
	if err != nil {
		return replayStep{}, err
	}
	envelope, err := parseExportPayload(payload.Request)
	if err != nil || envelope.reference.ID != "" {
		envelope, err = parseReplayEnvelope(payload.Request)
	}
	if err != nil || envelope.reference.ID != "" || envelope.blob == "" {
		return replayStep{}, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence,
			cause: errors.New("service call request must be an inline Avro payload")}
	}
	request, err := reader.codec.DecodeOptions.DecodeBlob(envelope.blob)
	if err != nil {
		return replayStep{}, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, cause: err}
	}
	step := replayStep{service: &serviceCallStep{
		sequence: payload.Sequence, callID: payload.CallID, endpoint: payload.Endpoint, service: payload.Service,
		operation: payload.Operation, request: request, namespace: payload.Surface.Namespace,
		caller: payload.Surface.CallerNamespace, mode: strings.ToLower(payload.Mode), waitFor: strings.ToLower(payload.WaitFor),
		admittedAt: event.Sequence,
	}}
	switch {
	case event.Kind == "ServiceCallStarted" && payload.resumedAtAdmission():
		step.service.outcome = serviceOutcome(payload, false)
		step.resolved = event.Recorded
	case event.Kind == "ServiceCallStarted":
	default:
		if err := step.resolveServiceCall(ctx, event, payload, reader); err != nil {
			return replayStep{}, err
		}
	}
	return step, nil
}

// recordServiceCallOutcome binds a terminal event to the open call it
// closes.
func (step *replayStep) recordServiceCallOutcome(ctx context.Context, event historyEvent, reader replayPayloadReader) error {
	call := step.service
	payload, err := decodeServiceCallEvent(event)
	if err != nil {
		return err
	}
	if call == nil || !step.resolved.IsZero() || payload.Sequence != call.sequence || payload.CallID != call.callID ||
		payload.Endpoint != call.endpoint || payload.Service != call.service || payload.Operation != call.operation ||
		strings.ToLower(payload.WaitFor) != call.waitFor {
		return errors.New("service call outcome differs from its recorded admission")
	}
	return step.resolveServiceCall(ctx, event, payload, reader)
}

func (step *replayStep) resolveServiceCall(ctx context.Context, event historyEvent, payload serviceCallEvent, reader replayPayloadReader) error {
	call := step.service
	switch event.Kind {
	case "ServiceCallCompleted":
		if payload.Status != "completed" {
			return errors.New("service call completion disagrees with its status")
		}
		call.outcome = serviceOutcome(payload, true)
		if len(payload.Response) != 0 && string(payload.Response) != "null" {
			result, err := reader.readEnvelope(ctx, payloadcodec.WorkflowResult, payload.Response)
			if err != nil {
				return &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, reason: "payload_type_mismatch", cause: err}
			}
			call.result, call.resultSequence = result, event.Sequence
		}
	case "ServiceCallFailed", "ServiceCallCancelled":
		cancelled := event.Kind == "ServiceCallCancelled"
		if cancelled != (payload.Status == "cancelled") {
			return errors.New("service call failure disagrees with its status")
		}
		call.outcome = serviceOutcome(payload, false)
		call.outcome.Failed, call.outcome.Cancelled = true, cancelled
		call.outcome.FailureType, call.outcome.Message = payload.ExceptionType, payload.Message
		if call.outcome.FailureType == "" {
			call.outcome.FailureType = "service_operation_failed"
			if cancelled {
				call.outcome.FailureType = workflow.ServiceOperationCancelled
			}
		}
	default:
		return errors.New("unsupported service call event")
	}
	step.resolved, step.resolvedAt = event.Recorded, event.Sequence
	return nil
}

func serviceOutcome(payload serviceCallEvent, completed bool) workflowcontext.ServiceOperationOutcome {
	return workflowcontext.ServiceOperationOutcome{
		ServiceCallID: payload.CallID, Status: payload.Status, Outcome: payload.Outcome, BindingKind: payload.BindingKind,
		LinkedWorkflowID: payload.LinkedID, LinkedRunID: payload.LinkedRun, Completed: completed,
	}
}

// opensServiceCall reports whether a ServiceCall event at sequence admits a
// new call rather than closing the open one before it.
func opensServiceCall(kind string, sequence int, steps []replayStep) bool {
	if kind == "ServiceCallStarted" || sequence != len(steps) || len(steps) == 0 {
		return true
	}
	last := steps[len(steps)-1]
	return last.service == nil || !last.resolved.IsZero()
}

// mismatch names what the workflow changed about a recorded call, or
// returns "".
func (call *serviceCallStep) mismatch(operation workflowcontext.ServiceOperation, decode avro.DecodeOptions) string {
	if call.endpoint != operation.Endpoint || call.service != operation.Service || call.operation != operation.Operation {
		return "workflow changed the service operation's endpoint, service or operation"
	}
	request, err := decode.DecodeBlob(operation.Request)
	if err != nil || !call.request.Equal(request) {
		return "workflow changed the service operation's request"
	}
	target := strings.ToLower(operation.Namespace)
	if call.namespace != "" && ((target != "" && call.namespace != target) || (target == "" && call.caller != "" && call.namespace != call.caller)) {
		return "workflow changed the service operation's target namespace"
	}
	if call.waitFor != operation.WaitFor || (call.mode != "" && call.mode != operation.Mode) {
		return "workflow changed what the service operation waits for"
	}
	return ""
}

func (r *workflowReplay) callServiceOperation(operation workflowcontext.ServiceOperation, destination any, source workflowcontext.Source) (workflowcontext.ServiceOperationOutcome, error) {
	var none workflowcontext.ServiceOperationOutcome
	if err := r.canRun(); err != nil {
		return none, err
	}
	// Native's scope guard refuses a service call as a scope member.
	if err := r.scopeMember(r.takeScope(), serviceOperationKind); err != nil {
		return none, err
	}
	if err := r.beforeSchedule(serviceOperationKind, rootScope, source); err != nil {
		return none, err
	}
	if r.refusedInOldCleanup(func(step replayStep) bool { return step.service != nil }) {
		return none, errors.New("service operations are unavailable while the workflow cleans up after cancellation")
	}
	if r.cursor == len(r.steps) {
		if err := r.refuseUncovered("Nexus operations", "start"); err != nil {
			return none, err
		}
		return none, r.yield(&workflowCommand{
			Type: serviceOperationCommand, TaskQueue: operation.Queue, source: source,
			serviceOperationFields: &serviceOperationFields{
				Endpoint: operation.Endpoint, Service: operation.Service, Operation: operation.Operation,
				Request: &avroEnvelope{Codec: "avro", Blob: operation.Request}, Namespace: operation.Namespace,
				Mode: operation.Mode, WaitFor: operation.WaitFor, WaitTimeoutSeconds: operation.WaitTimeoutSeconds,
				IdempotencyKey: operation.IdempotencyKey, TargetWorkflowID: operation.TargetWorkflowID,
				TargetRunID: operation.TargetRunID, BusinessKey: operation.BusinessKey,
				DuplicateStartPolicy: operation.DuplicateStartPolicy, Labels: operation.Labels, Memo: operation.Memo,
				SearchAttributes: operation.SearchAttributes, Metadata: operation.Metadata,
			},
		})
	}
	step := r.steps[r.cursor]
	if step.service == nil {
		return none, r.wrongCommand("service operation", step.kind(), source)
	}
	call := step.service
	if detail := call.mismatch(operation, r.reader.codec.DecodeOptions); detail != "" {
		r.fault = shapeMismatch(r.cursor+1, "service operation", "service operation", "recorded_command_detail_mismatch", detail, source)
		return none, r.fault
	}
	if err := r.atWait(step, serviceOperationKind, source); err != nil {
		return none, err
	}
	if step.resolved.IsZero() {
		return none, r.yield(nil)
	}
	// A signal operation completes with the codec's null, which an empty
	// result struct such as durableworkflow.Unit takes as no value.
	if call.outcome.Completed && call.resultSequence != 0 && (!call.result.IsNull() || !emptyStructPointer(destination)) {
		if err := call.result.Decode(destination); err != nil {
			r.fault = &workflowHistoryDecodeError{event: "ServiceCallCompleted", sequence: call.resultSequence, reason: "payload_type_mismatch", cause: err}
			return none, r.fault
		}
	}
	if err := r.advance(step.resolved); err != nil {
		return none, err
	}
	return call.outcome, nil
}

func emptyStructPointer(destination any) bool {
	target := reflect.TypeOf(destination)
	return target != nil && target.Kind() == reflect.Pointer && target.Elem().Kind() == reflect.Struct && target.Elem().NumField() == 0
}
