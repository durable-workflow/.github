package worker

import (
	"encoding/json"
	"errors"
	"time"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/workflow"
)

const (
	// timeoutCleanupCapability is the worker capability and manifest key
	// for deadline-triggered timeout cleanup (Server #1201).
	timeoutCleanupCapability = "timeout_cleanup"
	timeoutCleanupVersion    = 1
	// timeoutCleanupStartedEvent precedes the engine's cooperative
	// cancellation request, under the same command.
	timeoutCleanupStartedEvent = "WorkflowTimeoutCleanupStarted"
)

// checkTimeoutCleanupStart confirms that a timeout-cleanup request follows
// its WorkflowTimeoutCleanupStarted event under the same command, and that
// the event starts no other request.
func checkTimeoutCleanupStart(started *historyEvent, cancel *cancellationReplay) error {
	timeout := cancel != nil && cancel.cause.Cause == workflow.CancellationTimeout
	if started == nil && !timeout {
		return nil
	}
	if started == nil || !timeout || started.Sequence+1 != cancel.request || started.CommandID != cancel.cause.RequestID {
		return errors.New("workflow timeout cleanup does not match its recorded cancellation request")
	}
	return nil
}

// cleanupStarted is the sequence of the WorkflowTimeoutCleanupStarted event
// before a timeout-cleanup request, which replay skips with the request.
func (cancel *cancellationReplay) cleanupStarted() int {
	if cancel.cause.Cause != workflow.CancellationTimeout {
		return -1
	}
	return cancel.request - 1
}

// Timeout cleanup outcomes that a worker's completion records.
const (
	timeoutCleanupCompleted = "completed"
	timeoutCleanupFailed    = "failed"
)

// readTimeoutCleanupReplay reads the export of a run that a worker closed
// during timeout cleanup: WorkflowTimedOut on the closing workflow task,
// with the cleanup outcome completed or failed. It returns the delivered
// timeout request and the outcome.
func readTimeoutCleanupReplay(bundle *exportedHistoryBundle, history []historyEvent, terminal exportedHistoryEvent) (*cancellationReplay, string, error) {
	if output := bundle.Payloads.Output; output.Available || output.Codec != "" ||
		(len(output.Data) != 0 && string(output.Data) != "null") {
		return nil, "", errors.New("timed out workflow export has an unexpected output")
	}
	var closed struct {
		Cleanup *struct {
			Outcome    string    `json:"outcome"`
			Deadline   time.Time `json:"cleanup_deadline_at"`
			FinishedAt time.Time `json:"finished_at"`
		} `json:"timeout_cleanup"`
	}
	if err := json.Unmarshal(terminal.Payload, &closed); err != nil {
		return nil, "", errors.New("invalid recorded workflow timeout")
	}
	cleanup := closed.Cleanup
	if cleanup == nil || (cleanup.Outcome != timeoutCleanupCompleted && cleanup.Outcome != timeoutCleanupFailed) {
		return nil, "", errTimedOutByServer
	}
	if selectionTaskID(terminal.WorkflowTaskID) == "" {
		return nil, "", errors.New("workflow timeout cleanup outcome is missing its closing workflow task")
	}
	cancel, err := readCancellationHistory(history, bundle.Workflow.RunID)
	if err != nil {
		return nil, "", err
	}
	if cancel == nil || cancel.cause.Cause != workflow.CancellationTimeout || cancel.delivery == 0 ||
		terminal.Sequence <= cancel.delivery || terminal.Recorded.Before(cancel.at) {
		return nil, "", errors.New("timed out workflow history is missing its timeout cleanup delivery")
	}
	// Native records the outcome's deadline in whole seconds.
	if !cleanup.Deadline.Equal(cancel.cause.CleanupDeadline.Truncate(time.Second)) || cleanup.FinishedAt.After(terminal.Recorded) {
		return nil, "", errors.New("workflow timeout outcome does not match its recorded cleanup")
	}
	return cancel, cleanup.Outcome, nil
}

// matchTimeoutCleanupReplay compares the replayed outcome with the recorded
// cleanup outcome. A completed cleanup returned the delivered cancellation
// or a result; a failed one returned another error.
func matchTimeoutCleanupReplay(replayed replayResult, cancel *cancellationReplay, outcome string, sequence int, source workflowcontext.Source) error {
	failed := replayed.err != nil && replayed.workflowReturnedError && !errors.Is(replayed.err, cancel.cause)
	if outcome == timeoutCleanupFailed {
		if replayed.workflowReturnedError && !onlyCancelled(replayed.err) {
			return nil
		}
		if replayed.err != nil && !replayed.workflowReturnedError {
			return replayed.err
		}
		return shapeMismatch(sequence, "workflow timeout cleanup", "different workflow outcome",
			"recorded_command_mismatch", "workflow finished the timeout cleanup that its history records as failed", source)
	}
	if failed {
		return shapeMismatch(sequence, "workflow timeout cleanup", "workflow failure",
			"recorded_command_mismatch", "workflow failed the timeout cleanup that its history records as completed", source)
	}
	return matchCancelledReplay(replayed, cancel, sequence, source)
}

// errTimedOutByServer marks a hard timeout, or timeout cleanup that expired
// at the hard deadline: the Server closed the run, so there is no workflow
// outcome to compare.
var errTimedOutByServer = errors.New("workflow timed out without a workflow outcome")

// withoutTimeoutClose drops what the Server recorded when it timed the run
// out: the timer and activity stops of its open work, which carry no
// workflow command, after the last event workflow code caused. history
// excludes the terminal WorkflowTimedOut.
func withoutTimeoutClose(history []historyEvent) []historyEvent {
	end := len(history)
	for end > 0 {
		event := history[end-1]
		var stop struct {
			CommandID *string `json:"workflow_command_id"`
			Reason    *string `json:"cancellation_reason"`
		}
		if json.Unmarshal(event.Payload, &stop) != nil || stop.CommandID != nil || event.CommandID != "" {
			break
		}
		timer := event.Kind == "TimerCancelled" && selectionTaskID(event.TaskID) == ""
		activity := event.Kind == "ActivityCancelled" && stop.Reason == nil
		if !timer && !activity {
			break
		}
		end--
	}
	return history[:end]
}
