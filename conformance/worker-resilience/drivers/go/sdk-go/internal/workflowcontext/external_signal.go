package workflowcontext

import "errors"

// ExternalSignal is a prepared signal_external_workflow command.
type ExternalSignal struct {
	WorkflowID string
	RunID      string
	SignalName string
	Arguments  string
}

// ExternalSignalOutcome is the recorded result of an external signal.
type ExternalSignalOutcome struct {
	Outcome   string
	Reason    string
	Message   string
	TargetRun string
}

// WithExternalSignalRuntime provides the replay-owned external signal call.
func WithExternalSignalRuntime(ctx Context, send func(ExternalSignal, Source) (ExternalSignalOutcome, error)) Context {
	ctx.externalSignal = send
	return ctx
}

// SignalExternalWorkflow sends or replays one external signal.
func SignalExternalWorkflow(ctx Context, signal ExternalSignal, source Source) (ExternalSignalOutcome, error) {
	if ctx.externalSignal == nil {
		return ExternalSignalOutcome{}, errors.New("external signals require an executing workflow")
	}
	ctx.observe()
	return ctx.externalSignal(signal, source)
}
