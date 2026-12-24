package workflow

import (
	"encoding/json"
	"errors"
	"reflect"
	"strings"
	"time"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// ServiceOperationWait chooses when CallServiceOperation returns.
type ServiceOperationWait string

const (
	// ServiceOperationWaitCompleted waits until the call closes and returns
	// its result. It is the default.
	ServiceOperationWaitCompleted ServiceOperationWait = "completed"
	// ServiceOperationWaitAccepted returns once the target namespace has
	// admitted the call and started its handler, with the durable call ID
	// and no result. The call keeps running, and its later outcome does not
	// reach the workflow.
	ServiceOperationWaitAccepted ServiceOperationWait = "accepted"
)

// ServiceOperationDuplicateStartPolicy chooses what a start_workflow
// operation does when its bound workflow instance is already running.
type ServiceOperationDuplicateStartPolicy string

const (
	// ServiceOperationRejectDuplicate fails the call with
	// instance_already_started. It is the Server's default.
	ServiceOperationRejectDuplicate ServiceOperationDuplicateStartPolicy = "reject_duplicate"
	// ServiceOperationReturnExistingActive links the call to the running
	// instance instead of starting another.
	ServiceOperationReturnExistingActive ServiceOperationDuplicateStartPolicy = "return_existing_active"
)

// Failure types a ServiceOperationError can carry. A handler's own failure
// carries the target's exception type instead, and a boundary refusal its
// refusal reason, such as missing_required_role.
const (
	// ServiceOperationUnknownTarget: the endpoint, service or operation does
	// not exist in the target namespace.
	ServiceOperationUnknownTarget = "unknown_target"
	// ServiceOperationTimedOut: the operation's deadline_policy expired
	// before the call closed.
	ServiceOperationTimedOut = "ServiceCallTimedOut"
	// ServiceOperationCancelled: the call was cancelled, by an operator or
	// because its target workflow was cancelled.
	ServiceOperationCancelled = "service_call_cancelled"
	// ServiceOperationInvocableCarrierUnavailable: the operation is an
	// invocable carrier (invocable_http), which Native does not send.
	ServiceOperationInvocableCarrierUnavailable = "invocable_carrier_unavailable"
	// ServiceOperationIssuedActivityUnavailable: the operation's
	// activity_execution binding names an already issued activity.
	ServiceOperationIssuedActivityUnavailable = "issued_activity_unavailable"
	// ServiceOperationExternalRequestUnsupported: the request was stored by
	// reference, which Native does not carry to the target namespace.
	ServiceOperationExternalRequestUnsupported = "external_request_payload_unsupported"
)

// ServiceOperationOptions are the call options of a service operation. The
// zero value calls the operation in the workflow's own namespace and waits
// for its result.
//
// The call's deadline is the operation's deadline_policy in the target
// namespace's catalog, not a call option. When it expires the call fails
// with ServiceOperationTimedOut.
type ServiceOperationOptions struct {
	// Namespace is the target namespace. Empty calls the operation in the
	// workflow's own namespace.
	Namespace string
	// WaitFor chooses when the call returns. The default is
	// ServiceOperationWaitCompleted.
	WaitFor ServiceOperationWait
	// WaitTimeout is recorded with the call as wait_timeout_seconds, a whole
	// number of seconds from 1 to 60. Zero omits it.
	WaitTimeout time.Duration
	// IdempotencyKey names the call in the target operation. A later call
	// from the same run with the same key reuses the first call instead of
	// starting another. Empty lets the Server derive a key from the run and
	// the command's sequence.
	IdempotencyKey string
	// TargetWorkflowID and TargetRunID name the workflow a signal_workflow,
	// update_workflow or query_workflow operation addresses when its binding
	// names none.
	TargetWorkflowID string
	TargetRunID      string
	// TaskQueue overrides the queue a start_workflow or activity_execution
	// operation's binding would otherwise leave as default.
	TaskQueue string
	// BusinessKey, Labels, Memo, SearchAttributes and DuplicateStartPolicy
	// are the start options of the workflow a start_workflow operation
	// starts. The binding's own values come first.
	BusinessKey          string
	Labels               map[string]string
	Memo                 map[string]any
	SearchAttributes     map[string]any
	DuplicateStartPolicy ServiceOperationDuplicateStartPolicy
	// Metadata is stored on the call record. The Server's own keys
	// (caller_sdk_language, caller_workflow_instance_id,
	// caller_workflow_run_id and workflow_sequence) are refused.
	Metadata map[string]string
}

// ServiceOperationResult is the recorded outcome of a service operation that
// did not fail.
type ServiceOperationResult[Out any] struct {
	// ServiceCallID is the durable call ID, also visible in the caller
	// history surface and on the target namespace's service-call routes.
	ServiceCallID string
	// Completed reports a closed call, whose Value holds its result. It is
	// false for ServiceOperationWaitAccepted, which returns at admission.
	Completed bool
	// Status is the call's lifecycle status (completed, started or
	// accepted) and Outcome its boundary outcome.
	Status  string
	Outcome string
	// BindingKind is the operation's resolved handler binding, such as
	// workflow_run or activity_execution.
	BindingKind string
	// LinkedWorkflowID and LinkedRunID name the workflow the call started,
	// signalled or updated, or the run that hosts its activity.
	LinkedWorkflowID string
	LinkedRunID      string
	// Value is the operation's result. A signal operation completes with
	// no value.
	Value Out
}

// ServiceOperationError is the recorded failure or cancellation of a
// service operation. It is a durable result, not a task failure: replay
// returns the same error, and the workflow decides what to do.
type ServiceOperationError struct {
	// ServiceCallID is the durable call ID. It is empty only when the
	// Server recorded none.
	ServiceCallID string
	// Endpoint, Service, Operation and Namespace name the call as authored.
	// Namespace is empty for the workflow's own namespace.
	Endpoint  string
	Service   string
	Operation string
	Namespace string
	// Status is failed or cancelled, and Outcome the boundary outcome, such
	// as handler_failed, rejected_not_found, timed_out or cancelled.
	Status  string
	Outcome string
	// Type is the stable failure type: one of the ServiceOperation*
	// constants, a boundary refusal reason, or the target's exception type.
	Type string
	// Message is the Server's or the target's human-readable detail.
	Message string
	// Cancelled reports a ServiceCallCancelled outcome.
	Cancelled bool
}

func (err *ServiceOperationError) Error() string {
	verb := "failed"
	if err.Cancelled {
		verb = "was cancelled"
	}
	text := "service operation " + err.Endpoint + "/" + err.Service + "/" + err.Operation + " " + verb
	if err.Type != "" {
		text += " (" + err.Type + ")"
	}
	if err.Message != "" {
		text += ": " + err.Message
	}
	return text
}

// reservedServiceMetadata are the call metadata keys the Server stamps.
var reservedServiceMetadata = []string{
	"caller_sdk_language", "caller_workflow_instance_id", "caller_workflow_run_id", "workflow_sequence",
}

// CallServiceOperation calls an operation in the service catalog (Nexus),
// usually one another namespace publishes, as a durable workflow command.
// The Server admits the call at the operation's service boundary and runs
// its handler in the target namespace: it starts, signals, updates or
// queries a workflow, or schedules an activity there.
//
// By default it waits for the call to close and returns its result. A
// failed or cancelled call returns a *ServiceOperationError. With
// ServiceOperationWaitAccepted it returns once the call is admitted.
//
// Replay returns the recorded outcome and never sends the call again. It
// refuses a changed endpoint, service, operation, request, target
// namespace or WaitFor.
//
// If the workflow's cooperative cancellation is requested while it waits,
// the Server asks the workflow the call started to cancel under the same
// request, and the call returns a *CancellationError once that workflow
// closes. The Server accepts such a request only for a start_workflow
// operation whose cancellation_policy allows cancel and propagates it.
//
// Payload protection doesn't cover it, because the request can cross
// namespaces. With a payload protector, the run fails at the call. It can't be
// called inside a cancellation scope, from a parallel branch or a Select, from
// a signal or update handler, or from a condition predicate.
func CallServiceOperation[In, Out any](ctx Context, ref durableworkflow.ServiceOperationRef[In, Out], input In, options ServiceOperationOptions) (ServiceOperationResult[Out], error) {
	defer workflowcontext.Pause(ctx.state())()
	operation, err := serviceOperation(ref, input, options)
	if err != nil {
		return ServiceOperationResult[Out]{}, err
	}
	return callServiceOperation[Out](ctx, operation, workflowcontext.Caller())
}

// PrepareServiceOperation snapshots a service operation call. Get makes the
// call as CallServiceOperation does. All and Select do not take service
// operation futures, because the Server does not run a service call as a
// member of a parallel group or a selection.
func PrepareServiceOperation[In, Out any](ref durableworkflow.ServiceOperationRef[In, Out], input In, options ServiceOperationOptions) (*Future[ServiceOperationResult[Out]], error) {
	operation, err := serviceOperation(ref, input, options)
	if err != nil {
		return nil, err
	}
	future := &Future[ServiceOperationResult[Out]]{operation: preparedOperation{kind: serviceOperationKind, name: ref.Name()}}
	future.run = func(ctx Context, source workflowcontext.Source) (ServiceOperationResult[Out], error) {
		return callServiceOperation[Out](ctx, operation, source)
	}
	return future, nil
}

func callServiceOperation[Out any](ctx Context, operation workflowcontext.ServiceOperation, source workflowcontext.Source) (ServiceOperationResult[Out], error) {
	var result ServiceOperationResult[Out]
	outcome, err := workflowcontext.CallServiceOperation(ctx.state(), operation, &result.Value, source)
	if err != nil {
		return ServiceOperationResult[Out]{}, err
	}
	if outcome.Failed {
		return ServiceOperationResult[Out]{}, &ServiceOperationError{
			ServiceCallID: outcome.ServiceCallID, Endpoint: operation.Endpoint, Service: operation.Service,
			Operation: operation.Operation, Namespace: operation.Namespace, Status: outcome.Status, Outcome: outcome.Outcome,
			Type: outcome.FailureType, Message: outcome.Message, Cancelled: outcome.Cancelled,
		}
	}
	result.ServiceCallID, result.Completed = outcome.ServiceCallID, outcome.Completed
	result.Status, result.Outcome, result.BindingKind = outcome.Status, outcome.Outcome, outcome.BindingKind
	result.LinkedWorkflowID, result.LinkedRunID = outcome.LinkedWorkflowID, outcome.LinkedRunID
	return result, nil
}

// serviceOperation validates a call and encodes its request and options.
func serviceOperation[In, Out any](ref durableworkflow.ServiceOperationRef[In, Out], input In, options ServiceOperationOptions) (workflowcontext.ServiceOperation, error) {
	var operation workflowcontext.ServiceOperation
	for _, name := range []string{ref.Endpoint(), ref.Service(), ref.Operation()} {
		if !validServiceText(name) {
			return operation, errors.New("service operation requires endpoint, service and operation names of 1 to 255 bytes without surrounding whitespace")
		}
	}
	if reflect.TypeFor[In]().Kind() != reflect.Struct {
		return operation, errors.New("service operation requires an input struct")
	}
	for _, text := range []string{options.Namespace, options.IdempotencyKey, options.TargetWorkflowID, options.TargetRunID,
		options.TaskQueue, options.BusinessKey} {
		if text != "" && !validServiceText(text) {
			return operation, errors.New("service operation options must be empty or 1 to 255 bytes without surrounding whitespace")
		}
	}
	switch options.WaitFor {
	case "":
		options.WaitFor = ServiceOperationWaitCompleted
	case ServiceOperationWaitCompleted, ServiceOperationWaitAccepted:
	default:
		return operation, errors.New("invalid service operation WaitFor")
	}
	switch options.DuplicateStartPolicy {
	case "", ServiceOperationRejectDuplicate, ServiceOperationReturnExistingActive:
	default:
		return operation, errors.New("invalid service operation duplicate start policy")
	}
	if options.WaitTimeout != 0 {
		if options.WaitTimeout < time.Second || options.WaitTimeout > time.Minute || options.WaitTimeout%time.Second != 0 {
			return operation, errors.New("service operation WaitTimeout must be a whole number of seconds from 1 to 60")
		}
		seconds := int64(options.WaitTimeout / time.Second)
		operation.WaitTimeoutSeconds = &seconds
	}
	arguments, err := avro.ValueOf([]any{input})
	if err != nil {
		return operation, err
	}
	request, err := avro.EncodeBlob(arguments)
	if err != nil {
		return operation, err
	}
	for _, key := range reservedServiceMetadata {
		if _, reserved := options.Metadata[key]; reserved {
			return operation, errors.New("service operation metadata cannot set the Server's key " + key)
		}
	}
	metadata := map[string]string{"caller_sdk_language": "sdk-go"}
	for key, value := range options.Metadata {
		if key == "" {
			return operation, errors.New("service operation metadata keys must not be empty")
		}
		metadata[key] = value
	}
	operation = workflowcontext.ServiceOperation{
		Endpoint: ref.Endpoint(), Service: ref.Service(), Operation: ref.Operation(), Request: request,
		Namespace: options.Namespace, Mode: "sync", WaitFor: string(options.WaitFor), WaitTimeoutSeconds: operation.WaitTimeoutSeconds,
		IdempotencyKey: options.IdempotencyKey, TargetWorkflowID: options.TargetWorkflowID, TargetRunID: options.TargetRunID,
		Queue: options.TaskQueue, BusinessKey: options.BusinessKey, DuplicateStartPolicy: string(options.DuplicateStartPolicy),
	}
	// encoding/json writes map keys in sorted order, so each object is
	// deterministic.
	if operation.Metadata, err = json.Marshal(metadata); err != nil {
		return operation, err
	}
	for _, object := range []struct {
		target *[]byte
		value  any
		empty  bool
	}{
		{&operation.Labels, options.Labels, len(options.Labels) == 0},
		{&operation.Memo, options.Memo, len(options.Memo) == 0},
		{&operation.SearchAttributes, options.SearchAttributes, len(options.SearchAttributes) == 0},
	} {
		if object.empty {
			continue
		}
		if *object.target, err = json.Marshal(object.value); err != nil {
			return operation, errors.New("service operation labels, memo and search attributes must encode as JSON objects")
		}
	}
	return operation, nil
}

func validServiceText(text string) bool {
	return text != "" && len(text) <= 255 && utf8.ValidString(text) && strings.TrimSpace(text) == text && !hasControl(text)
}
