package durableworkflow

// Unit is the result type for operations that return no value.
type Unit struct{}

// Ref identifies an operation with input type In and result type Out.
// The wire name is part of the durable contract and must remain stable when
// a Go function moves or is renamed.
type Ref[In, Out any] struct {
	name string
}

// Name returns the explicit wire name of the operation.
func (r Ref[In, Out]) Name() string {
	return r.name
}

// WorkflowRef is a typed reference to a workflow.
type WorkflowRef[In, Out any] struct{ Ref[In, Out] }

// ActivityRef is a typed reference to an activity.
type ActivityRef[In, Out any] struct{ Ref[In, Out] }

// SignalRef is a typed reference to a workflow signal.
type SignalRef[In any] struct{ Ref[In, Unit] }

// MessageStreamRef is a typed reference to an inbound message stream of a
// workflow instance. Each message carries one In.
type MessageStreamRef[In any] struct{ Ref[In, Unit] }

// QueryRef is a typed reference to a read-only workflow query.
type QueryRef[In, Out any] struct{ Ref[In, Out] }

// UpdateRef is a typed reference to a workflow update.
type UpdateRef[In, Out any] struct{ Ref[In, Out] }

// Workflow names a workflow with one input struct and one result.
func Workflow[In, Out any](name string) WorkflowRef[In, Out] {
	return WorkflowRef[In, Out]{Ref[In, Out]{name: name}}
}

// Activity names an activity with one input struct and one result.
func Activity[In, Out any](name string) ActivityRef[In, Out] {
	return ActivityRef[In, Out]{Ref[In, Out]{name: name}}
}

// Signal names a signal with one input struct and no result.
func Signal[In any](name string) SignalRef[In] {
	return SignalRef[In]{Ref[In, Unit]{name: name}}
}

// MessageStream names an inbound message stream whose messages carry one
// input struct. A stream name has 1 to 128 letters, digits, periods,
// underscores, colons or hyphens.
func MessageStream[In any](name string) MessageStreamRef[In] {
	return MessageStreamRef[In]{Ref[In, Unit]{name: name}}
}

// Query names a query with one input struct and one result.
func Query[In, Out any](name string) QueryRef[In, Out] {
	return QueryRef[In, Out]{Ref[In, Out]{name: name}}
}

// Update names an update with one input struct and one result.
func Update[In, Out any](name string) UpdateRef[In, Out] {
	return UpdateRef[In, Out]{Ref[In, Out]{name: name}}
}

// ServiceOperationRef is a typed reference to an operation in the service
// catalog (Nexus): an endpoint, a service under it and an operation on that
// service. In is the request and Out the result. The target namespace is a
// call option, so one reference can address the same operation in any
// namespace that publishes it.
type ServiceOperationRef[In, Out any] struct {
	endpoint, service, operation string
}

// ServiceOperation names a service operation by its catalog endpoint,
// service and operation names.
func ServiceOperation[In, Out any](endpoint, service, operation string) ServiceOperationRef[In, Out] {
	return ServiceOperationRef[In, Out]{endpoint: endpoint, service: service, operation: operation}
}

// Endpoint returns the catalog endpoint name.
func (r ServiceOperationRef[In, Out]) Endpoint() string { return r.endpoint }

// Service returns the catalog service name.
func (r ServiceOperationRef[In, Out]) Service() string { return r.service }

// Operation returns the catalog operation name.
func (r ServiceOperationRef[In, Out]) Operation() string { return r.operation }

// Name returns endpoint/service/operation, for logs and errors.
func (r ServiceOperationRef[In, Out]) Name() string {
	return r.endpoint + "/" + r.service + "/" + r.operation
}
