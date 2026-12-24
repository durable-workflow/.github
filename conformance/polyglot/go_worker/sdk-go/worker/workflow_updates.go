package worker

import (
	"encoding/base64"
	"errors"
	"fmt"
	"strings"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/worker/internal/failure"
	"go.durable-workflow.com/sdk/workflow"
)

const updateHandlerUnavailableReason = "update_handler_unavailable"

// The exception classes that this SDK gives an update's failure.
const (
	failedUpdateClass    = "GoUpdateHandlerFailure"
	unknownUpdateClass   = "GoUnknownUpdate"
	undecodedUpdateClass = "GoUpdateDecodeFailure"
)

type updateHandlerUnavailable struct {
	name     string
	sequence int
}

func (err *updateHandlerUnavailable) Error() string {
	return fmt.Sprintf("workflow update handler %q is unavailable at history sequence %d", err.name, err.sequence)
}

type updateCommand struct {
	UpdateID       string `json:"update_id,omitempty"`
	Message        string `json:"message,omitempty"`
	ExceptionClass string `json:"exception_class,omitempty"`
	ExceptionType  string `json:"exception_type,omitempty"`
	NonRetryable   *bool  `json:"non_retryable,omitempty"`
}

func oversizedUpdateResult(id string) *workflowCommand {
	return &workflowCommand{
		Type: "fail_update",
		updateCommand: updateCommand{
			UpdateID: id, Message: "Go update result exceeds the Server limit", ExceptionClass: "GoUpdateResultTooLarge",
		},
	}
}

// answerUpdate runs an update's handler. It returns the answer and the scope
// cancellations that the handler requested.
func (r *workflowReplay) answerUpdate(update *workflowUpdate, live bool) (command *workflowCommand, requests []workflowCommand, decodeFault *workflowHistoryDecodeError) {
	failed := &workflowCommand{
		Type: "fail_update",
		updateCommand: updateCommand{
			UpdateID: update.ID, Message: "Go update handler failed", ExceptionClass: failedUpdateClass,
		},
	}
	defer func() {
		if recover() != nil {
			failed.Message = "Go update handler panicked"
			command, requests = failed, nil
		}
	}()
	handler, found := r.updateHandlers[update.Name]
	if !found {
		failed.ExceptionClass, failed.Message = unknownUpdateClass, "Go update handler is not registered"
		return failed, nil, nil
	}
	input, err := r.reader.handlerArgument(r.taskContext, payload.UpdateInput, "avro", update.Arguments, false)
	if err != nil {
		return failedUpdateArguments(failed, update, err)
	}
	ctx, stop := r.handlerContext(workflowcontext.ReadOnlyContext(r.operationContext), live)
	defer stop()
	var authored []workflowCommand
	ctx = workflowcontext.WithScopeRuntime(ctx, r.handlerScopeRuntime(update, live, &authored))
	output, err := handler.execute(workflow.Context(ctx), input, r.watch.run)
	if r.fault != nil {
		return failed, nil, nil
	}
	if err != nil {
		var inputError *handlerInputError
		var outputError *handlerOutputError
		switch {
		case errors.As(err, &inputError):
			return failedUpdateArguments(failed, update, err)
		case errors.As(err, &outputError):
			failed.ExceptionClass, failed.Message = "GoUpdateEncodeFailure", "Go update result could not be encoded"
		default:
			classified, nonRetryable := failure.ClassifyApplication(err)
			if classified != nil {
				class := strings.TrimSpace(boundedHandlerText(classified.Type, 255))
				message := strings.TrimSpace(boundedHandlerText(classified.Message, 4096))
				if class != "" && message != "" {
					failed.ExceptionClass, failed.Message = class, message
					failed.NonRetryable = &nonRetryable
				}
			}
		}
		return failed, nil, nil
	}
	if limit := r.payloadLimits.payload(); live && limit > 0 && base64.StdEncoding.EncodedLen(len(output)) > limit {
		return oversizedUpdateResult(update.ID), nil, nil
	}
	return &workflowCommand{
		Type: "complete_update", updateCommand: updateCommand{UpdateID: update.ID},
		Result: &avroEnvelope{Codec: "avro", Blob: base64.StdEncoding.EncodeToString(output)},
	}, authored, nil
}

func failedUpdateArguments(command *workflowCommand, update *workflowUpdate, cause error) (*workflowCommand, []workflowCommand, *workflowHistoryDecodeError) {
	command.ExceptionClass = undecodedUpdateClass
	command.ExceptionType = "update_argument_decode_failed"
	command.Message = "Go update arguments could not be decoded"
	nonRetryable := true
	command.NonRetryable = &nonRetryable
	return command, nil, &workflowHistoryDecodeError{
		event: "UpdateAccepted", sequence: update.accepted, reason: "payload_type_mismatch", cause: cause,
	}
}
