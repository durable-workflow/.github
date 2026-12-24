package workflow

import (
	"errors"
	"reflect"
	"strings"
	"unicode"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// ExternalSignalOutcome classifies a signal that was not delivered.
type ExternalSignalOutcome string

const (
	// ExternalSignalTargetNotFound reports that no workflow with that ID
	// exists in the namespace, or that the requested run isn't one of its
	// runs. Reason is instance_not_found or run_not_found.
	ExternalSignalTargetNotFound ExternalSignalOutcome = "target_not_found"
	// ExternalSignalTargetClosed reports that the target run has closed, or
	// that the requested run was replaced by continue-as-new. Reason is
	// run_not_active or historical_run.
	ExternalSignalTargetClosed ExternalSignalOutcome = "target_closed"
	// ExternalSignalRejected reports that the target or the Server refused
	// the signal, for example unknown_signal, invalid_signal_arguments or
	// self_target.
	ExternalSignalRejected ExternalSignalOutcome = "rejected"
)

// ExternalSignalError is the recorded outcome of a signal that
// SignalExternalWorkflow could not deliver. It is a durable result, not a
// task failure: replay returns the same error, and the workflow decides what
// to do.
type ExternalSignalError struct {
	// WorkflowID and RunID name the requested target. RunID is empty when
	// the call named no run.
	WorkflowID string
	RunID      string
	// TargetRunID is the run the Server resolved, when it resolved one.
	TargetRunID string
	SignalName  string
	Outcome     ExternalSignalOutcome
	// Reason is the Server's stable reason, such as run_not_active.
	Reason string
	// Message is the Server's human-readable detail.
	Message string
}

func (err *ExternalSignalError) Error() string {
	if err.Reason == "" {
		return "external signal " + err.SignalName + " to workflow " + err.WorkflowID + ": " + string(err.Outcome)
	}
	return "external signal " + err.SignalName + " to workflow " + err.WorkflowID + ": " + string(err.Outcome) + " (" + err.Reason + ")"
}

// SignalExternalWorkflow sends a signal to another workflow in the same
// namespace as a durable workflow command, and returns once the Server has
// recorded the outcome. It returns nil when the target run admitted the
// signal, and a *ExternalSignalError for a recorded failure. Replay returns
// the recorded outcome and never sends the signal again.
//
// workflowID names the target workflow. runID, when not empty, selects one
// of its runs; otherwise the signal goes to its current run. The target
// receives an ordinary signal, as if a client had sent it.
//
// Payload protection doesn't cover its arguments. With a payload protector,
// the run fails at the call. It can't be called from a parallel branch, a
// signal or update handler, or a condition predicate.
func SignalExternalWorkflow[In any](ctx Context, workflowID, runID string, ref durableworkflow.SignalRef[In], input In) error {
	defer workflowcontext.Pause(ctx.state())()
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) || utf8.RuneCountInString(name) > 191 || hasControl(name) || reflect.TypeFor[In]().Kind() != reflect.Struct {
		return errors.New("external signal requires a wire name of at most 191 characters and an input struct")
	}
	if names.Reserved(name) {
		return errors.New("signal name " + name + " is reserved by the workflow runtime")
	}
	if !validExternalID(workflowID) || (runID != "" && !validExternalID(runID)) {
		return errors.New("external signal target requires a workflow ID and optional run ID of 1 to 191 characters")
	}
	arguments, err := avro.ValueOf([]any{input})
	if err != nil {
		return err
	}
	blob, err := avro.EncodeBlob(arguments)
	if err != nil {
		return err
	}
	outcome, err := workflowcontext.SignalExternalWorkflow(ctx.state(), workflowcontext.ExternalSignal{
		WorkflowID: workflowID, RunID: runID, SignalName: name, Arguments: blob,
	}, workflowcontext.Caller())
	if err != nil {
		return err
	}
	if outcome.Outcome == "delivered" {
		return nil
	}
	return &ExternalSignalError{
		WorkflowID: workflowID, RunID: runID, TargetRunID: outcome.TargetRun, SignalName: name,
		Outcome: ExternalSignalOutcome(outcome.Outcome), Reason: outcome.Reason, Message: outcome.Message,
	}
}

func validExternalID(id string) bool {
	return utf8.ValidString(id) && strings.TrimSpace(id) != "" && utf8.RuneCountInString(id) <= 191 && !hasControl(id)
}

func hasControl(text string) bool {
	return strings.ContainsFunc(text, unicode.IsControl)
}
