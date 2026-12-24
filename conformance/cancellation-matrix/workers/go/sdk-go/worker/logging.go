package worker

import (
	"context"
	"errors"
	"fmt"
	"log/slog"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/transport"
)

type activityLoggerKey struct{}

// ActivityLogger returns the worker's logger with the activity identity and
// any trace identifiers from its run origin.
// Outside an activity callback it returns the process default logger.
func ActivityLogger(ctx context.Context) *slog.Logger {
	if logger, ok := ctx.Value(activityLoggerKey{}).(*slog.Logger); ok {
		return logger
	}
	return slog.Default()
}

func withActivityLogger(ctx context.Context, logger *slog.Logger, claim *activityClaim) context.Context {
	if logger == nil {
		logger = slog.Default()
	}
	logger = logger.With("activity_type", claim.Type, "activity_task_id", claim.TaskID, "activity_attempt_id", claim.AttemptID)
	if claim.RunID != "" {
		logger = logger.With("workflow_run_id", claim.RunID)
	}
	if claim.WorkflowType != "" {
		logger = logger.With("workflow_type", claim.WorkflowType)
	}
	if trace := activityTraceAttrs(claim); len(trace) != 0 {
		logger = logger.With(trace...)
	}
	return context.WithValue(ctx, activityLoggerKey{}, logger)
}

func activityTraceAttrs(claim *activityClaim) []any {
	if claim.traceParent == "" {
		return nil
	}
	return []any{"trace_id", claim.traceParent[3:35], "trace_parent_span_id", claim.traceParent[36:52]}
}

// claimedTask is the operational identity of the task a poll claimed. Its
// attributes are identifiers only, never arguments or results.
type claimedTask struct {
	activity   *activityClaim
	workflow   *workflowClaim
	query      *queryClaim
	validation *updateValidationClaim
	// retired reports that the task's callback outlived it and its slot
	// stopped taking work.
	retired bool
	// ended reports that the Server recorded the workflow's own error as the
	// outcome of the run.
	ended bool
}

func (task *claimedTask) attrs() []any {
	switch {
	case task == nil:
		return nil
	case task.activity != nil:
		claim := task.activity
		attrs := []any{"task_kind", "activity", "activity_type", claim.Type,
			"activity_task_id", claim.TaskID, "activity_attempt_id", claim.AttemptID}
		if claim.RunID != "" {
			attrs = append(attrs, "workflow_run_id", claim.RunID)
		}
		if claim.WorkflowType != "" {
			attrs = append(attrs, "workflow_type", claim.WorkflowType)
		}
		return append(attrs, activityTraceAttrs(claim)...)
	case task.workflow != nil:
		claim := task.workflow
		return []any{"task_kind", "workflow", "workflow_type", claim.Type,
			"workflow_task_id", claim.TaskID, "workflow_task_attempt", claim.Attempt,
			"workflow_run_id", claim.RunID}
	case task.query != nil:
		claim := task.query
		return []any{"task_kind", "query", "workflow_type", claim.Workflow,
			"query_task_id", claim.ID, "query_task_attempt", claim.Attempt,
			"workflow_run_id", claim.Run}
	case task.validation != nil:
		claim := task.validation
		return []any{"task_kind", "update_validation", "workflow_type", claim.Workflow,
			"update_validation_task_id", claim.ID, "update_validation_attempt", claim.Attempt,
			"workflow_run_id", claim.Run}
	}
	return nil
}

// failureAttrs describes err with a stable code, plus a reason or HTTP status
// when the error type has one, and its text. See failureText.
func failureAttrs(err error) []any {
	code, reason, status := classifyFailure(err)
	attrs := []any{"failure_code", code}
	if reason != "" {
		attrs = append(attrs, "failure_reason", reason)
	}
	if status != 0 {
		attrs = append(attrs, "http_status", status)
	}
	if text := failureText(err); text != "" {
		attrs = append(attrs, "error", text)
	}
	return attrs
}

// failureText is what a person reads to find the cause. A decoder's text can
// quote a payload value, so a decode failure is described by its place and the
// Go type instead.
func failureText(err error) string {
	const limit = 2048
	var (
		history *workflowHistoryDecodeError
		input   *handlerInputError
		output  *handlerOutputError
		codec   *avro.Error
		shape   *ShapeMismatch
	)
	switch {
	case err == nil:
		return ""
	case errors.As(err, &shape):
		return boundedHandlerText(shape.Error(), limit) +
			" Run the code that this run started with, or keep the old path for it with workflow.GetVersion."
	case errors.As(err, &history):
		return history.place()
	case errors.As(err, &input):
		return "the input doesn't fit the handler's Go type"
	case errors.As(err, &output):
		return "the handler's output can't be encoded"
	case errors.As(err, &codec):
		return ""
	}
	return boundedHandlerText(err.Error(), limit)
}

func classifyFailure(err error) (code, reason string, status int) {
	var (
		timeout   *ActivityTimeoutError
		mismatch  *ShapeMismatch
		history   *workflowHistoryDecodeError
		input     *handlerInputError
		output    *handlerOutputError
		panicked  *workflowPanicError
		oversized *workflowPayloadTooLarge
		codec     *avro.Error
		app       *durableworkflow.ApplicationError
		request   *transport.Error
		query     *queryFailure
		update    *updateHandlerUnavailable
		signal    *signalHandlerFault
	)
	switch {
	case err == nil:
		return "none", "", 0
	case errors.Is(err, errActivitySlotRetired):
		return "activity_slot_retired", "", 0
	case errors.Is(err, errWorkflowSlotRetired):
		return "workflow_slot_retired", "", 0
	case errors.Is(err, errQuerySlotRetired):
		return "query_slot_retired", "", 0
	case errors.As(err, &query):
		return "query_failure", query.Reason, 0
	case errors.Is(err, ErrWorkerShutdown):
		return "worker_shutdown", "", 0
	case errors.Is(err, errActivityLeaseExpiredBeforeReport):
		return "activity_lease_expired_before_report", "", 0
	case errors.As(err, &timeout):
		return "activity_timeout", string(timeout.Kind), 0
	case errors.Is(err, ErrActivityWorkerLost):
		return "activity_worker_lost", "", 0
	case errors.Is(err, ErrActivityCancelled):
		return "activity_cancelled", "", 0
	case errors.As(err, &signal):
		return "signal_handler_failure", "signal_handler_failed", 0
	case errors.As(err, &mismatch):
		return "shape_mismatch", mismatch.Reason, 0
	case errors.As(err, &history):
		return "decode_failure", history.reason, 0
	case errors.As(err, &update):
		return updateHandlerUnavailableReason, "", 0
	case errors.As(err, &input):
		return "decode_failure", avroCode(input), 0
	case errors.As(err, &output):
		return "malformed_output", avroCode(output), 0
	case errors.As(err, &panicked):
		return "workflow_panic", "", 0
	case errors.As(err, &oversized):
		return "payload_too_large", "", 0
	case errors.As(err, &codec):
		return "codec_error", string(codec.Code), 0
	case errors.As(err, &app):
		return "application_error", app.Type, 0
	case errors.As(err, &request):
		return "transport_error", request.Code, request.StatusCode
	case errors.Is(err, context.DeadlineExceeded):
		return "deadline_exceeded", "", 0
	case errors.Is(err, context.Canceled):
		return "canceled", "", 0
	}
	return errorTypeName(err), "", 0
}

func avroCode(err error) string {
	var codec *avro.Error
	if errors.As(err, &codec) {
		return string(codec.Code)
	}
	return ""
}

// errorTypeName names the first error in the tree that is not a generic
// errors.Join or fmt.Errorf wrapper.
func errorTypeName(err error) string {
	for {
		name := fmt.Sprintf("%T", err)
		switch name {
		case "*errors.joinError", "*fmt.wrapErrors":
			if causes := err.(interface{ Unwrap() []error }).Unwrap(); len(causes) > 0 && causes[0] != nil {
				err = causes[0]
				continue
			}
		case "*fmt.wrapError":
			if cause := errors.Unwrap(err); cause != nil {
				err = cause
				continue
			}
		}
		return name
	}
}
