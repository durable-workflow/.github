package worker

import (
	"context"

	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/workflow"
)

const protectedQueryCapability = "protected_query_tasks_v1"

type protectedQuery struct {
	// Contract is nil for a run that started before a worker registered.
	Contract          *protectedCommandContract `json:"contract"`
	RequireBuildMatch *bool                     `json:"require_build_match"`
	Build             *string                   `json:"build"`
	Fingerprint       *string                   `json:"fingerprint"`
}

func goQueryContract(name string) protectedCommandContract {
	return protectedCommandContract{Name: name, Parameters: []protectedCommandParameter{
		{Name: "input", Required: true, Type: "array"},
	}}
}

// goOpenQueryContract declares an unprotected query without constraining its
// arguments: one optional, nullable, untyped variadic parameter passes the
// caller's positional arguments to the worker as they are, as a query with no
// contract does. The worker still requires one input, or none for dw.Unit.
func goOpenQueryContract(name string) protectedCommandContract {
	return protectedCommandContract{Name: name, Parameters: []protectedCommandParameter{
		{Name: "input", Variadic: true, AllowsNull: true},
	}}
}

func (r *Registration) bindProtectedQuery(ctx context.Context, task *queryClaim, handler registeredHandler[workflow.ReadOnlyContext]) ([]byte, *queryFailure) {
	spec := task.Protected
	// Go registrations have no build ID, so they can only match an unset build.
	if spec.RequireBuildMatch == nil || (*spec.RequireBuildMatch && spec.Build != nil) ||
		(spec.Fingerprint != nil && r.workflowFingerprints[task.Workflow] != *spec.Fingerprint) ||
		(spec.Contract != nil && !spec.Contract.matches(goQueryContract(task.Name))) {
		return nil, newQueryFailure("query_rejected", "Protected query has an incompatible contract", nil)
	}
	arguments, err := r.protectedValidationArgument(ctx, payload.QueryInput, task.Codec, task.QueryArguments)
	if err != nil {
		return nil, queryInputFailure(err)
	}
	if err := handler.validateArgument(arguments); err != nil {
		return nil, newQueryFailure("invalid_query_arguments", "Protected query argument validation failed.", err)
	}
	return arguments, nil
}
