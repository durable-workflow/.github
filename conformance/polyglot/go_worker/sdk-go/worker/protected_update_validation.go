package worker

import (
	"context"
	"encoding/json"
	"errors"

	"go.durable-workflow.com/sdk/payload"
)

const protectedUpdateCapability = "protected_update_tasks_v1"

type protectedUpdateValidation struct {
	Contract         protectedCommandContract `json:"contract"`
	RequireValidator *bool                    `json:"require_validator"`
}

func goProtectedUpdateContract(name string) protectedCommandContract {
	// Native normalizes omitted allows_null on the existing Go update declaration.
	return protectedCommandContract{Name: name, Parameters: []protectedCommandParameter{
		{Name: "input", Required: true, Type: "array", AllowsNull: true},
	}}
}

func (r *Registration) protectedValidationArgument(ctx context.Context, boundary payload.Boundary, codec string, raw json.RawMessage) ([]byte, error) {
	reader := r.payloadReader()
	reader.codec.AllowPlainRead = false
	return reader.handlerArgument(ctx, boundary, codec, raw, false)
}

func (r *Registration) bindProtectedUpdate(ctx context.Context, task *updateValidationClaim, hasValidator bool) ([]byte, *updateValidationFailure, error) {
	if !r.protectedUpdates || r.payloadCodec.Protector == nil || task.Namespace != r.namespace {
		return nil, nil, r.http.WrapError("poll protected update validation", "invalid_protected_update_claim", nil)
	}
	handler, registered := r.updates[task.Workflow][task.Name]
	spec := task.Protected
	if !registered || spec.RequireValidator == nil || *spec.RequireValidator != hasValidator ||
		!spec.Contract.matches(goProtectedUpdateContract(task.Name)) {
		return nil, failedProtectedUpdate(), nil
	}
	args, err := r.protectedValidationArgument(ctx, payload.UpdateInput, task.Codec, task.Arguments)
	if err != nil {
		var referenceFailure *payloadReferenceReadError
		if errors.As(err, &referenceFailure) {
			return nil, nil, err
		}
		return nil, failedProtectedUpdate(), nil
	}
	if err := handler.validateArgument(args); err != nil {
		return nil, invalidProtectedUpdateArguments(), nil
	}
	return args, nil, nil
}

func failedProtectedUpdate() *updateValidationFailure {
	return &updateValidationFailure{Reason: "update_validation_worker_failed", Message: "Protected update validation failed."}
}

func invalidProtectedUpdateArguments() *updateValidationFailure {
	return &updateValidationFailure{Reason: "invalid_update_arguments", Message: "Protected update argument validation failed."}
}
