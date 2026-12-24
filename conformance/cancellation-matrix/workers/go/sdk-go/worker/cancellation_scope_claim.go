package worker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/workflow"
)

// scopeClaimLimit bounds the scope protocol calls of one workflow task.
const scopeClaimLimit = 32

// scopeReceipt is the answer of the open, prepare and deliver routes.
type scopeReceipt struct {
	Opened    *bool  `json:"opened"`
	Prepared  *bool  `json:"prepared"`
	Delivered *bool  `json:"delivered"`
	Released  bool   `json:"claim_released"`
	TaskID    string `json:"task_id"`
	RunID     string `json:"workflow_run_id"`
	ScopeID   string `json:"scope_id"`
	Sequence  int    `json:"sequence"`
	Reason    string `json:"reason"`
	Refresh   string `json:"history_refresh_page_token"`
	// Waits are the deliver route's receipts for the scope's signal and
	// condition waits.
	Waits []scopeWaitReceipt `json:"wait_cancellations"`
}

// scopeWaitReceipt is one frozen wait's outcome at a scope delivery.
type scopeWaitReceipt struct {
	Kind      string `json:"kind"`
	WaitID    string `json:"wait_id"`
	Sequence  int    `json:"sequence"`
	Cancelled *bool  `json:"cancelled"`
	EventID   string `json:"history_event_id"`
}

type scopeCheckpointReceipt struct {
	Checkpointed bool   `json:"checkpointed"`
	TaskID       string `json:"task_id"`
	RunID        string `json:"workflow_run_id"`
	Start        int    `json:"start_sequence"`
	Next         int    `json:"next_sequence"`
	Reason       string `json:"reason"`
	Refresh      string `json:"history_refresh_page_token"`
}

// errScopeWaiting ends a task whose scope delivery waits for a child to
// close. The child's close wakes the run again.
var errScopeWaiting = errors.New("cancellation scope delivery waits for its members")

// replayScopes runs the replay and makes the scope and prepared local
// activity calls it asks for, replaying again on the refreshed history
// after each one.
func (r *Registration) replayScopes(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	cancel *cancellationReplay, local *localActivities, replay func(workflowHistoryPage, *cancellationReplay) (replayResult, bool),
) (replayResult, bool) {
	result, abandoned := replay(history, cancel)
	scopeCalls, preparedCalls := 0, 0
	for (result.scopeIntent != nil || result.preparedIntent != nil) && !abandoned {
		if result.err != nil {
			return result, abandoned
		}
		var refreshed workflowHistoryPage
		var err error
		if intent := result.preparedIntent; intent != nil {
			if preparedCalls == preparedClaimLimit {
				return replayResult{err: errors.New("workflow task exceeded its prepared local activity calls")}, false
			}
			preparedCalls++
			refreshed, err = r.runPrepared(ctx, path, claim, history, intent, local)
		} else {
			if scopeCalls == scopeClaimLimit {
				return replayResult{err: errors.New("workflow task exceeded its cancellation scope calls")}, false
			}
			scopeCalls++
			refreshed, err = r.callScopeRoute(ctx, path, claim, history, result.scopeIntent)
			if cancel != nil && cancel.delivery == 0 && result.scopeIntent.route == "open" && scopeRunNotActive(err) {
				// The workflow gets the refusal at this scope and goes on.
				cancel.scopeRefused = result.scopeIntent.sequence
				err = nil
			}
		}
		if errors.Is(err, errScopeWaiting) || errors.Is(err, errPreparedWaiting) {
			// The claim ends without commands, as at any open wait.
			return replayResult{}, false
		}
		if errors.Is(err, errPreparedReleased) {
			// Native completed the claim when it scheduled the retry.
			return replayResult{skipReport: true}, false
		}
		if errors.Is(err, errLocalClaimLost) {
			// The Server's repair reclaims the task; report nothing.
			return replayResult{err: err, skipReport: true}, false
		}
		if err != nil {
			return replayResult{err: err}, false
		}
		history = refreshed
		if cancel == nil && local != nil && slices.ContainsFunc(history.Events, func(event historyEvent) bool {
			return event.Kind == cancellationRequestedEvent
		}) {
			// The run's cancellation arrived while the claim held a prepared
			// local activity, and reached it through its scope. The claim
			// continues as a cancellation claim, as a new claim would.
			observation, err := local.cancellationRequest()
			if err != nil {
				return replayResult{err: err, skipReport: true}, false
			}
			claim.Cancellation = observation
			return r.replayCancellationClaim(ctx, path, claim, history,
				func(history workflowHistoryPage, cancel *cancellationReplay) (replayResult, bool) {
					return r.replayScopes(ctx, path, claim, history, cancel, local, replay)
				})
		}
		result, abandoned = replay(history, cancel)
	}
	return result, abandoned
}

// scopeRunNotActive reports the Server's refusal of a new scope in a run that
// is being cancelled or is past its deadline.
func scopeRunNotActive(err error) bool {
	var refusal *transport.Error
	return errors.As(err, &refusal) && refusal.StatusCode == http.StatusConflict &&
		refusal.Code == workflow.CancellationScopeRunNotActive
}

// callScopeRoute returns the history after the call. When the Server refuses
// it, that is the history up to the refusal, with the turn's earlier commands
// if they were committed first.
func (r *Registration) callScopeRoute(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	intent *scopeIntent,
) (workflowHistoryPage, error) {
	if len(intent.checkpoint) != 0 {
		refreshed, err := r.checkpointScopePrefix(ctx, path, claim, history, intent)
		if err != nil {
			return history, err
		}
		history = refreshed
	}
	var body any
	operation := intent.route + " cancellation scope"
	switch intent.route {
	case "open":
		body = struct {
			workflowFence
			Sequence int    `json:"sequence"`
			Parent   string `json:"parent_scope_id"`
			Shield   bool   `json:"shield_parent"`
		}{claim.workflowFence, intent.sequence, intent.parent, intent.shielded}
	default:
		body = struct {
			workflowFence
			ScopeID   string `json:"scope_id"`
			RequestID string `json:"request_id"`
			Sequence  int    `json:"sequence"`
			Kind      string `json:"call_kind"`
			Span      int    `json:"sequence_span"`
			Operation *int   `json:"operation_sequence"`
			Members   int    `json:"operation_sequence_span"`
		}{claim.workflowFence, intent.scopeID, intent.requestID, intent.boundary.Operation, intent.boundary.Kind, 1, nil, 1}
	}
	route := path + "/cancellation-scopes/" + intent.route
	deadline := claim.LeaseExpires.Add(-5 * time.Second)
	for wait := 100 * time.Millisecond; ; wait = min(wait*2, 2*time.Second) {
		var receipt scopeReceipt
		err := r.http.Request(ctx, operation, http.MethodPost, route, protocolHeader, protocolVersion, body, &receipt)
		var refusal *transport.Error
		if err != nil && errors.As(err, &refusal) && refusal.Code == "cancellation_scope_child_completion_not_established" {
			return workflowHistoryPage{}, errScopeWaiting
		}
		if err != nil {
			return history, err
		}
		if receipt.TaskID != claim.TaskID || receipt.Released {
			return workflowHistoryPage{}, fmt.Errorf("%s receipt does not keep this claim", operation)
		}
		switch intent.route {
		case "open":
			if receipt.Opened == nil || !*receipt.Opened || receipt.Sequence != intent.sequence || receipt.ScopeID == "" {
				return workflowHistoryPage{}, fmt.Errorf("%s receipt does not match the request", operation)
			}
		case "prepare":
			if receipt.Prepared == nil || !*receipt.Prepared {
				return workflowHistoryPage{}, fmt.Errorf("%s receipt does not match the request", operation)
			}
		case "deliver":
			if receipt.Reason == "cancellation_scope_activity_stop_not_acknowledged" {
				// The activity has not stopped yet. Its worker acknowledges
				// the stop at its next heartbeat.
				if time.Now().Add(wait).After(deadline) {
					return workflowHistoryPage{}, errScopeWaiting
				}
				select {
				case <-ctx.Done():
					return workflowHistoryPage{}, ctx.Err()
				case <-time.After(wait):
				}
				continue
			}
			if receipt.Delivered == nil || !*receipt.Delivered {
				return workflowHistoryPage{}, fmt.Errorf("%s receipt does not match the request", operation)
			}
		}
		token := receipt.Refresh
		if token == "" {
			token = "MA=="
		}
		refreshed, err := r.refreshCancellationHistory(ctx, path, claim, history, token)
		if err == nil && intent.route == "deliver" {
			err = checkWaitReceipts(receipt.Waits, refreshed.Events)
		}
		return refreshed, err
	}
}

// checkWaitReceipts refuses a delivery whose wait receipts do not name the
// outcomes recorded in the refreshed history. A cancelled wait names its
// SignalWaitCancelled or ConditionWaitCancelled event. A wait that kept its
// own outcome names that event.
func checkWaitReceipts(receipts []scopeWaitReceipt, history []historyEvent) error {
	invalid := errors.New("cancellation scope delivery receipt does not match the recorded wait outcomes")
	byID := make(map[string]historyEvent, len(history))
	opened := make(map[string]int)
	for _, event := range history {
		byID[event.ID] = event
		if kind := map[string]string{"SignalWaitOpened": "signal", "ConditionWaitOpened": "condition"}[event.Kind]; kind != "" {
			var wait struct {
				Signal    string `json:"signal_wait_id"`
				Condition string `json:"condition_wait_id"`
				Sequence  int    `json:"sequence"`
			}
			if json.Unmarshal(event.Payload, &wait) == nil {
				opened[kind+":"+wait.Signal+wait.Condition] = wait.Sequence
			}
		}
	}
	for _, receipt := range receipts {
		event, recorded := byID[receipt.EventID]
		sequence, open := opened[receipt.Kind+":"+receipt.WaitID]
		if receipt.EventID == "" || !recorded || receipt.Cancelled == nil || receipt.WaitID == "" || !open ||
			receipt.Sequence < 1 || sequence != receipt.Sequence {
			return invalid
		}
		if !*receipt.Cancelled {
			continue
		}
		var stop scopedWaitStopEvent
		want := map[string]string{"signal": signalWaitCancelledEvent, "condition": conditionWaitCancelledEvent}[receipt.Kind]
		if event.Kind != want || json.Unmarshal(event.Payload, &stop) != nil || stop.Stop == nil ||
			stop.SignalWait+stop.ConditionWait != receipt.WaitID || stop.Sequence != receipt.Sequence {
			return invalid
		}
	}
	return nil
}

// checkpoint commits commands under the claim. They can hold the outcome of a
// local activity, which a new claim would run again, so it is repeated like a
// report. Native knows a repeated checkpoint by its ID.
func (r *Registration) checkpoint(ctx context.Context, claim *workflowClaim, operation, route string, body, receipt any) error {
	return r.deliverReport(ctx, operation, (&claimedTask{workflow: claim}).attrs(), func(ctx context.Context, _ bool) error {
		return r.http.Request(ctx, operation, http.MethodPost, route, protocolHeader, protocolVersion, body, receipt)
	})
}

func (r *Registration) checkpointScopePrefix(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage,
	intent *scopeIntent,
) (workflowHistoryPage, error) {
	commands := append([]workflowCommand{}, intent.checkpoint...)
	if err := r.prepareWorkflowCommands(commands); err != nil {
		return workflowHistoryPage{}, err
	}
	if err := r.uploadWorkflowResults(ctx, claim, commands); err != nil {
		return workflowHistoryPage{}, err
	}
	body := struct {
		workflowFence
		ID       string            `json:"checkpoint_id"`
		Start    int               `json:"start_sequence"`
		Commands []workflowCommand `json:"commands"`
	}{claim.workflowFence, fmt.Sprintf("%s:%d:%d", claim.TaskID, claim.Attempt, intent.start), intent.start, commands}
	var receipt scopeCheckpointReceipt
	if err := r.checkpoint(ctx, claim, "checkpoint cancellation scope prefix", path+"/cancellation-scopes/checkpoint", body, &receipt); err != nil {
		return workflowHistoryPage{}, err
	}
	if !receipt.Checkpointed || receipt.TaskID != claim.TaskID || receipt.Start != intent.start {
		return workflowHistoryPage{}, errors.New("cancellation scope checkpoint receipt does not match the request")
	}
	token := receipt.Refresh
	if token == "" {
		token = "MA=="
	}
	return r.refreshCancellationHistory(ctx, path, claim, history, token)
}
