package worker

import (
	"context"
	"errors"
	"slices"

	"go.durable-workflow.com/sdk/payload"
)

const protectedSignalCapability = "protected_signal_validation_v1"

type protectedCommandParameter struct {
	Name             string  `json:"name"`
	Position         int     `json:"position"`
	Required         bool    `json:"required"`
	Variadic         bool    `json:"variadic"`
	DefaultAvailable bool    `json:"default_available"`
	Default          *string `json:"default"`
	Type             string  `json:"type"`
	AllowsNull       bool    `json:"allows_null"`
}

type protectedCommandContract struct {
	Name       string                      `json:"name"`
	Parameters []protectedCommandParameter `json:"parameters"`
}

func (contract protectedCommandContract) matches(expected protectedCommandContract) bool {
	return contract.Name == expected.Name && slices.Equal(contract.Parameters, expected.Parameters)
}

type protectedSignalValidation struct {
	Contract protectedCommandContract `json:"contract"`
}

func goSignalContract(name string) protectedCommandContract {
	return protectedCommandContract{Name: name, Parameters: []protectedCommandParameter{
		{Name: "input", Required: true, Type: "array"},
	}}
}

func (r *Registration) reportProtectedSignalValidation(ctx context.Context, task *updateValidationClaim) error {
	if !r.protectedSignals || r.payloadCodec.Protector == nil || task.Namespace != r.namespace || task.SignalName == "" ||
		task.UpdateID != "" || task.Name != "" ||
		(len(task.Arguments) != 0 && string(task.Arguments) != "null") ||
		task.Protected != nil {
		return r.http.WrapError("poll protected signal validation", "invalid_protected_signal_claim", nil)
	}
	handler, registered := r.signals[task.Workflow][task.SignalName]
	if !registered || !task.Signal.Contract.matches(goSignalContract(task.SignalName)) {
		return r.rejectProtectedSignal(ctx, task, "Protected signal validation failed.", "protected_signal_validation_failed")
	}
	argument, err := r.protectedValidationArgument(ctx, payload.SignalInput, task.Codec, task.SignalArguments)
	if err != nil {
		var unavailable *payloadReferenceReadError
		if errors.As(err, &unavailable) {
			return err
		}
		return r.rejectProtectedSignal(ctx, task, "Protected signal validation failed.", "protected_signal_validation_failed")
	}
	if err := handler.validateArgument(argument); err != nil {
		return r.rejectProtectedSignal(ctx, task, "Protected signal argument validation failed.", "invalid_signal_arguments")
	}
	return r.reportUpdateValidation(ctx, task, nil, "approved")
}

func (r *Registration) rejectProtectedSignal(ctx context.Context, task *updateValidationClaim, message, reason string) error {
	failure := &updateValidationFailure{Message: message, Reason: reason}
	return r.reportUpdateValidation(ctx, task, failure, validationOutcome(failure))
}
