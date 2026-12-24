package workflowcontext

import "errors"

// ServiceOperation is a prepared start_service_operation command.
type ServiceOperation struct {
	Endpoint  string
	Service   string
	Operation string
	// Request is the Avro argument list, base64 encoded.
	Request string
	// Namespace is the target namespace, or empty for the caller's own.
	Namespace            string
	Mode                 string
	WaitFor              string
	WaitTimeoutSeconds   *int64
	IdempotencyKey       string
	TargetWorkflowID     string
	TargetRunID          string
	Queue                string
	BusinessKey          string
	DuplicateStartPolicy string
	// Labels, Memo, SearchAttributes and Metadata are JSON objects, or nil.
	Labels           []byte
	Memo             []byte
	SearchAttributes []byte
	Metadata         []byte
}

// ServiceOperationOutcome is the recorded outcome of a service operation.
// Failed is set for a ServiceCallFailed or ServiceCallCancelled outcome.
type ServiceOperationOutcome struct {
	ServiceCallID    string
	Status           string
	Outcome          string
	BindingKind      string
	LinkedWorkflowID string
	LinkedRunID      string
	Completed        bool
	Failed           bool
	Cancelled        bool
	FailureType      string
	Message          string
}

// WithServiceOperationRuntime provides the replay-owned service call.
func WithServiceOperationRuntime(ctx Context, call func(ServiceOperation, any, Source) (ServiceOperationOutcome, error)) Context {
	ctx.serviceOperation = call
	return ctx
}

// CallServiceOperation sends or replays one service operation. A completed
// call decodes its response into destination.
func CallServiceOperation(ctx Context, operation ServiceOperation, destination any, source Source) (ServiceOperationOutcome, error) {
	if ctx.serviceOperation == nil {
		return ServiceOperationOutcome{}, errors.New("service operations require an executing workflow")
	}
	ctx.observe()
	return ctx.serviceOperation(operation, destination, source)
}
