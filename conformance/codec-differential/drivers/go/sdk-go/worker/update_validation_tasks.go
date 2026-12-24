package worker

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/workflow"
)

const updateValidationPath = "/api/worker/update-validation-tasks"

var errUpdateValidationSlotRetired = errors.New("update validation slot is retired")

type updateValidationFence struct {
	LeaseOwner string `json:"lease_owner"`
	Attempt    int    `json:"update_validation_attempt"`
}

type updateValidationClaim struct {
	updateValidationFence
	workflowObservation
	ID              string                     `json:"update_validation_task_id"`
	UpdateID        string                     `json:"update_id"`
	Kind            string                     `json:"task_kind"`
	Queue           string                     `json:"task_queue"`
	Name            string                     `json:"update_name"`
	Arguments       json.RawMessage            `json:"update_arguments"`
	Protected       *protectedUpdateValidation `json:"protected_update"`
	Lease           time.Time                  `json:"lease_expires_at"`
	Namespace       string                     `json:"namespace"`
	SignalName      string                     `json:"signal_name"`
	Signal          *protectedSignalValidation `json:"protected_signal"`
	SignalArguments json.RawMessage            `json:"signal_arguments,omitempty"`
}

type updateValidationFailure struct {
	Message         string `json:"message"`
	Reason          string `json:"reason,omitempty"`
	ChangeID        string `json:"change_id,omitempty"`
	RecordedVersion *int   `json:"recorded_version,omitempty"`
}

// RunOneUpdateValidation polls one validation task and reports its verdict.
func (r *Registration) RunOneUpdateValidation(ctx context.Context) (bool, error) {
	return r.runOneUpdateValidation(ctx, ctx, nil)
}

func (r *Registration) runOneUpdateValidation(pollContext, taskParent context.Context, claimed *claimedTask) (bool, error) {
	if r == nil || r.http == nil {
		return false, errors.New("worker is not registered")
	}
	if err := enterSlot(pollContext, r.validationSlot); err != nil {
		return false, err
	}
	defer func() { <-r.validationSlot }()
	if r.closing.Load() {
		return false, errors.New("worker registration is closing")
	}
	if r.validationRetired {
		return false, errUpdateValidationSlotRetired
	}
	if !r.protectedSignals && !r.protectedUpdates && len(r.validators) == 0 {
		return false, errors.New("worker has no registered update validators")
	}
	request := struct {
		WorkerID       string `json:"worker_id"`
		TaskQueue      string `json:"task_queue"`
		TimeoutSeconds int    `json:"timeout_seconds"`
		PollRequestID  string `json:"poll_request_id"`
	}{WorkerID: r.workerID, TaskQueue: r.taskQueue, TimeoutSeconds: r.pollTimeoutSeconds(), PollRequestID: r.validationPollRequest.current()}
	var response struct {
		Task *updateValidationClaim `json:"task"`
	}
	start := time.Now()
	err := r.pollTransport().Request(pollContext, "poll update validation", http.MethodPost, updateValidationPath+"/poll", protocolHeader, workflowTurnsProtocol, request, &response)
	r.validationPollRequest.answered(err)
	r.recordPoll(pollContext, "update_validation", start, response.Task != nil, err)
	if err != nil || response.Task == nil {
		return false, err
	}
	task := response.Task
	if claimed != nil {
		claimed.validation = task
	}
	if task.ID == "" || task.Run == "" || task.Kind != "update_validation" ||
		task.Queue != r.taskQueue || task.Attempt < 1 || task.LeaseOwner != r.workerID || task.Lease.IsZero() {
		return true, &transport.Error{Operation: "poll update validation", Endpoint: r.http.Endpoint(), Code: "invalid_update_validation_claim"}
	}
	if err := pollContext.Err(); err != nil {
		return true, err
	}
	ctx, cancel := context.WithDeadline(taskParent, task.Lease)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return true, err
	}
	if task.Signal != nil {
		return true, r.reportProtectedSignalValidation(ctx, task)
	}
	if task.UpdateID != task.ID || task.Name == "" || task.SignalName != "" ||
		(len(task.SignalArguments) != 0 && string(task.SignalArguments) != "null") {
		return true, r.http.WrapError("poll update validation", "invalid_update_validation_claim", nil)
	}
	verdict, fault, abandoned := r.executeUpdateValidation(ctx, task)
	if abandoned {
		r.validationRetired = true
		r.logger.WarnContext(taskParent, "Retired Go update validation slot", (&claimedTask{validation: task}).attrs()...)
	}
	if err := ctx.Err(); err != nil {
		return true, err
	}
	var patch *unsupportedStagedPatch
	if errors.As(fault, &patch) {
		failure := &updateValidationFailure{Reason: unsupportedStagedPatchReason, Message: "Worker lacks support for this patch.",
			ChangeID: patch.changeID, RecordedVersion: &patch.version}
		return true, r.reportUpdateValidation(ctx, task, failure, "released")
	}
	if fault != nil {
		return true, fault
	}
	return true, r.reportUpdateValidation(ctx, task, verdict, validationOutcome(verdict))
}

func (r *Registration) executeUpdateValidation(ctx context.Context, task *updateValidationClaim) (*updateValidationFailure, error, bool) {
	handler, ok := r.validators[task.Workflow][task.Name]
	if task.Protected != nil {
		args, failure, err := r.bindProtectedUpdate(ctx, task, ok)
		if err != nil || failure != nil || !ok {
			return failure, err, false
		}
		workflowHandler, err := r.observedWorkflow(&task.workflowObservation)
		if err != nil {
			return nil, err, false
		}
		return r.executeUpdateValidator(ctx, task, workflowHandler, handler, args)
	}
	if !ok {
		return nil, errors.New("Go update validator is not registered"), false
	}
	workflowHandler, err := r.observedWorkflow(&task.workflowObservation)
	if err != nil {
		return nil, err, false
	}
	reader := r.payloadReader()
	reader.codec = payload.Codec{DecodeOptions: reader.codec.DecodeOptions}
	args, err := reader.handlerArgument(ctx, payload.UpdateInput, task.Codec, task.Arguments, false)
	if err != nil {
		var referenceFailure *payloadReferenceReadError
		if errors.As(err, &referenceFailure) {
			return nil, err, false
		}
		return &updateValidationFailure{Message: "Go update arguments could not be decoded"}, nil, false
	}
	return r.executeUpdateValidator(ctx, task, workflowHandler, handler, args)
}

func (r *Registration) executeUpdateValidator(ctx context.Context, task *updateValidationClaim,
	workflowHandler registeredHandler[workflow.Context], handler registeredHandler[workflow.ReadOnlyContext], args []byte,
) (*updateValidationFailure, error, bool) {
	view, err, abandoned := r.replayObservation(ctx, &task.workflowObservation, workflowHandler)
	if err != nil {
		return nil, err, abandoned
	}
	if abandoned {
		return nil, errors.New("Go validation replay exceeded its task budget"), true
	}
	type callbackResult struct {
		rejection error
		fault     error
	}
	done := make(chan callbackResult, 1)
	go func() {
		result := callbackResult{fault: errors.New("Go update validator ended without returning")}
		defer func() {
			if recover() != nil {
				result.fault = errors.New("Go update validator panicked")
			}
			done <- result
		}()
		_, rejection := handler.call(view, args)
		result = callbackResult{rejection: rejection}
	}()
	select {
	case result := <-done:
		if result.rejection == nil {
			if result.fault != nil && task.Protected != nil {
				return failedProtectedUpdate(), nil, false
			}
			return nil, result.fault, false
		}
		var inputError *handlerInputError
		if errors.As(result.rejection, &inputError) {
			if task.Protected != nil {
				return invalidProtectedUpdateArguments(), nil, false
			}
			return &updateValidationFailure{Message: "Go update arguments could not be decoded"}, nil, false
		}
		if task.Protected != nil {
			return &updateValidationFailure{Reason: "update_validator_rejected", Message: "The protected update validator rejected the request."}, nil, false
		}
		message := boundedHandlerText(result.rejection.Error(), 4096)
		if message == "" {
			message = "Go update validator rejected the request"
		}
		return &updateValidationFailure{Message: message}, nil, false
	case <-ctx.Done():
		return nil, ctx.Err(), true
	}
}

func validationOutcome(failure *updateValidationFailure) string {
	if failure == nil {
		return "approved"
	}
	switch failure.Reason {
	case "protected_signal_validation_failed", "update_validation_worker_failed":
		return "failed"
	default:
		return "rejected"
	}
}

func (r *Registration) reportUpdateValidation(ctx context.Context, task *updateValidationClaim, failure *updateValidationFailure, outcome string) error {
	const operation = "report update validation"
	request := struct {
		updateValidationFence
		RegistrationToken string                   `json:"registration_token"`
		Failure           *updateValidationFailure `json:"failure,omitempty"`
	}{updateValidationFence: task.updateValidationFence, RegistrationToken: r.token, Failure: failure}
	var receipt struct {
		Task     string `json:"update_validation_task_id"`
		UpdateID string `json:"update_id"`
		Attempt  int    `json:"update_validation_attempt"`
		Outcome  string `json:"outcome"`
	}
	action := "approve"
	if failure != nil {
		action = "reject"
	}
	path := updateValidationPath + "/" + url.PathEscape(task.ID) + "/" + action
	if err := r.http.Request(ctx, operation, http.MethodPost, path, protocolHeader, workflowTurnsProtocol, request, &receipt); err != nil {
		return err
	}
	expectedUpdateID := task.UpdateID
	if task.Signal != nil {
		expectedUpdateID = task.ID
	}
	if receipt.Task != task.ID || receipt.UpdateID != expectedUpdateID || receipt.Attempt != task.Attempt || receipt.Outcome != outcome {
		return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_update_validation_receipt"}
	}
	return nil
}
