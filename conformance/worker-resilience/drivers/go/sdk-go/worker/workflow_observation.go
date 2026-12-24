package worker

import (
	"context"
	"encoding/json"
	"errors"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/workflow"
)

// workflowObservation is the frozen history and clock carried by a read-only task.
type workflowObservation struct {
	workflowTurnProjection
	WorkflowID        string          `json:"workflow_id"`
	Run               string          `json:"run_id"`
	Workflow          string          `json:"workflow_type"`
	Codec             string          `json:"payload_codec"`
	WorkflowArguments json.RawMessage `json:"workflow_arguments"`
	History           []historyEvent  `json:"history_events"`
	LastSequence      int             `json:"last_history_sequence"`
	Clock             replayClock     `json:"replay_clock"`
}

func (r *Registration) observedWorkflow(task *workflowObservation) (registeredHandler[workflow.Context], error) {
	handler, registered := r.workflows[task.Workflow]
	if !registered {
		return handler, errors.New("workflow type is not registered")
	}
	if len(task.History) == 0 || task.History[len(task.History)-1].Sequence != task.LastSequence || !task.Clock.validFor(task.Run) {
		return handler, errors.New("observation requires a complete history snapshot and its replay clock")
	}
	return handler, nil
}

func (r *Registration) replayObservation(ctx context.Context, task *workflowObservation, workflowHandler registeredHandler[workflow.Context]) (workflow.ReadOnlyContext, error, bool) {
	reader := r.payloadReader()
	workflowArgs, err := reader.handlerArgument(ctx, payload.WorkflowInput, task.Codec, task.WorkflowArguments, workflowHandler.unitInput)
	if err != nil {
		return workflow.ReadOnlyContext{}, err, false
	}
	prefix := task.History
	if !task.Clock.matchesHistory(prefix) {
		return workflow.ReadOnlyContext{}, errors.New("history does not match its canonical replay clock"), false
	}
	prefix = withoutParentCloseRecords(prefix, func(event historyEvent) string { return event.Kind })
	prefix = withoutServerClose(prefix)
	tail := prefix[len(prefix)-1]
	turns, flags, err := r.observedTurns(task, prefix)
	if err != nil {
		return workflow.ReadOnlyContext{}, err, false
	}
	// The workflow's next step in an open run is one that its own task still
	// has to take. In a closed run there is none.
	runOpen := true
	switch tail.Kind {
	case "WorkflowCompleted", "WorkflowFailed", "WorkflowContinuedAsNew", "WorkflowTerminated", "WorkflowTimedOut", "WorkflowCancelled":
		runOpen = false
		prefix = prefix[:len(prefix)-1]
	}
	if tail.Kind == "WorkflowCancelled" {
		if closed, err := decodeCancellationEvent(tail, task.Run); err == nil {
			if stopped, found := closed.closedByServer(); found {
				prefix = stopped.before(prefix)
			}
		}
	}
	cancellation, err := readCancellationHistory(prefix, task.Run)
	if err != nil {
		return workflow.ReadOnlyContext{}, err, false
	}
	if err := ctx.Err(); err != nil {
		return workflow.ReadOnlyContext{}, err, false
	}
	replay, abandoned := runWorkflowReplay(ctx, prefix, task.Clock.Start, workflowArgs, workflowHandler, replayOptions{
		offline: true, updateHandlers: r.updates[task.Workflow], runID: task.Run,
		identity:       workflowcontext.Identity{WorkflowID: task.WorkflowID, RunID: task.Run},
		signalHandlers: r.signals[task.Workflow],
		reader:         reader, turns: turns, behaviorFlags: flags,
		observeContext: true, cancellation: cancellation,
		runOpen:     runOpen,
		closingTask: workflowClosingTask(tail.Kind, tail.TaskID),
	})
	if replay.workflowReturnedError {
		// The error is how the run ended, not a replay failure, so the run's
		// state can still be read.
		return replay.observation, nil, abandoned
	}
	return replay.observation, replay.err, abandoned
}

// observedTurns returns the turns that an observation carries, and the behavior
// flags recorded in them.
func (r *Registration) observedTurns(task *workflowObservation, prefix []historyEvent) ([]workflowTaskTurn, *replayBehaviorFlags, error) {
	if err := r.checkRecordedStagedPatches(prefix); err != nil {
		return nil, nil, err
	}
	flags, err := task.workflowTurnProjection.snapshotBehaviorFlags(prefix, true)
	return task.Turns, flags, err
}

// withoutServerClose drops a terminate or an immediate cancel from the end of
// an observed history (#341). The Server closes the run in one transaction:
// the request, the stops of the run's open work, and the terminal event, all
// bound to one workflow command. Workflow code authored none of it, so a
// query or update validation reads the state before the request, as the
// Python and Rust SDKs do.
func withoutServerClose(history []historyEvent) []historyEvent {
	if len(history) < 2 {
		return history
	}
	tail := history[len(history)-1]
	var requested string
	switch tail.Kind {
	case "WorkflowTerminated":
		requested = "TerminateRequested"
	case "WorkflowCancelled":
		requested = "CancelRequested"
	default:
		return history
	}
	command := closeCommandID(tail)
	if command == "" {
		return history
	}
	for i := len(history) - 2; i > 0; i-- {
		if history[i].Kind == requested && closeCommandID(history[i]) == command {
			return history[:i]
		}
	}
	return history
}

func closeCommandID(event historyEvent) string {
	var command struct {
		ID string `json:"workflow_command_id"`
	}
	if json.Unmarshal(event.Payload, &command) != nil {
		return ""
	}
	return command.ID
}
