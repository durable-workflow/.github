package worker

import (
	"context"
	"errors"

	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/metrics"
)

func (r *Registration) stickyKey(claim *workflowClaim) stickyKey {
	return stickyKey{workflowID: claim.WorkflowID, runID: claim.RunID, buildID: r.stickyBuild}
}

// loadClaimHistory returns the claim's complete history. With the sticky
// cache, a suffix claim joins the cached prefix to the delivered events when
// the two meet exactly. Anything else reads the whole history again: the
// cache is never the only evidence for a replay.
func (r *Registration) loadClaimHistory(ctx context.Context, path string, claim *workflowClaim) (workflowHistoryPage, error) {
	if r.sticky == nil {
		return r.loadWorkflowHistory(ctx, path, claim)
	}
	key := r.stickyKey(claim)
	history, err := r.loadStickyHistory(ctx, path, claim, key)
	if err == nil && key.valid() {
		// Keep a private copy: the cache must hold what was delivered, not
		// what a replay might do to its own copy.
		claim.sticky = &stickySnapshot{key: key, events: cloneHistoryEvents(history.Events)}
	}
	return history, err
}

func (r *Registration) loadStickyHistory(ctx context.Context, path string, claim *workflowClaim, key stickyKey) (workflowHistoryPage, error) {
	after := 0
	if claim.HistoryAfter != nil {
		after = *claim.HistoryAfter
	}
	if after == 0 {
		// A full history: a cold claim, or one the Server already replays
		// cold because another worker took the run or its affinity expired.
		forced := claim.StickyMode == stickyForcedCold
		reason := claim.StickyMode
		if reason == "" {
			reason = "full_history"
		}
		history, err := r.loadWorkflowHistory(ctx, path, claim)
		if err == nil {
			r.sticky.replayed(key, false, forced, reason)
		}
		return history, err
	}
	reason := ""
	switch {
	case !key.valid():
		reason = "claim_identity"
	case claim.StickyMode != stickyHitExpected:
		reason = "replay_mode"
	case after < 0 || after > claim.LastSequence || claim.HistoryLast == nil || *claim.HistoryLast != claim.LastSequence:
		reason = "history_position"
	}
	var prefix []historyEvent
	if reason == "" {
		prefix, reason = r.sticky.take(key, after)
	}
	if reason == "" {
		history, err := r.continueWorkflowHistory(ctx, path, claim, workflowHistoryPage{Events: prefix})
		switch {
		case err == nil && contiguousHistory(history.Events):
			r.sticky.replayed(key, true, false, "")
			return history, nil
		case err != nil && (ctx.Err() != nil || isTransportError(err)):
			// The task fails, and settleStickyClaim drops the run's entry.
			return workflowHistoryPage{}, err
		}
		reason = "suffix_discontinuous"
	}
	// The suffix can't be joined: drop what this worker kept for the run and
	// read every page from the first event.
	r.sticky.evict(key, reason)
	history, err := r.loadFullWorkflowHistory(ctx, path, claim)
	if err == nil {
		r.sticky.replayed(key, false, true, reason)
	}
	return history, err
}

// loadFullWorkflowHistory reads a suffix claim's whole history, from the
// first event, as a cold claim would have delivered it. Native reads a null
// cursor under the claim's own snapshot. Without workflow turns, the run may
// have grown since the claim, so events past the claim's last sequence are
// left out.
func (r *Registration) loadFullWorkflowHistory(ctx context.Context, path string, claim *workflowClaim) (workflowHistoryPage, error) {
	var history workflowHistoryPage
	cursor := ""
	for first := true; first || cursor != ""; first = false {
		page, err := r.fetchWorkflowHistoryPage(ctx, path, claim.workflowFence, cursor)
		if err != nil {
			return workflowHistoryPage{}, err
		}
		if page.TaskID != claim.TaskID || page.Attempt != claim.Attempt ||
			(claim.Turn != nil && (page.LastSequence == nil || *page.LastSequence != claim.LastSequence)) {
			return workflowHistoryPage{}, errors.New("workflow history page changed the claim snapshot")
		}
		if len(page.Events)+len(page.Turns)+len(page.Inputs) == 0 || (page.Next != "" && page.Next == cursor) {
			return workflowHistoryPage{}, errors.New("workflow history pagination did not advance within the claim")
		}
		if remaining := claim.LastSequence - len(history.Events); claim.Turn == nil && len(page.Events) >= remaining {
			page.Events, page.Next = page.Events[:max(remaining, 0)], ""
		}
		if err := history.appendPage(page.workflowHistoryPage, claim); err != nil {
			return workflowHistoryPage{}, err
		}
		cursor = page.Next
	}
	if len(history.Events) != claim.LastSequence || !contiguousHistory(history.Events) {
		return workflowHistoryPage{}, errors.New("workflow history does not reach the end of the claim")
	}
	return history, nil
}

func contiguousHistory(events []historyEvent) bool {
	_, complete := stickyHistorySize(events)
	return complete
}

func isTransportError(err error) bool {
	var request *transport.Error
	return errors.As(err, &request)
}

// stickyCompletionClaim keeps the claim's history and returns the completion's
// sticky_cache member, or nil when the completion closes the run or the
// history can't be kept.
func (r *Registration) stickyCompletionClaim(claim *workflowClaim, commands []workflowCommand) *stickyClaim {
	if r.sticky == nil || claim.sticky == nil {
		return nil
	}
	snapshot := claim.sticky
	if stickyClosesRun(commands) {
		snapshot.closed = true
		return nil
	}
	if !r.sticky.remember(snapshot.key, snapshot.events) {
		return nil
	}
	counts, _, _ := r.sticky.snapshot()
	return &stickyClaim{
		WorkerID: r.workerID, WorkflowID: snapshot.key.workflowID, RunID: snapshot.key.runID,
		BuildID: snapshot.key.buildID, TTLSeconds: int(stickyCacheTTL.Seconds()),
		LastSequence: len(snapshot.events), Metrics: counts,
	}
}

// settleStickyClaim drops the run's history unless the task's completion
// kept it.
func (r *Registration) settleStickyClaim(claim *workflowClaim) {
	if r.sticky == nil || claim.stickyKept {
		return
	}
	key := r.stickyKey(claim)
	if !key.valid() {
		return
	}
	reason := "task_not_completed"
	if claim.sticky != nil && claim.sticky.closed {
		reason = "run_closed"
	}
	r.sticky.evict(key, reason)
}

func (r *Registration) observeSticky(note stickyNote) {
	if r.metrics != nil {
		r.metrics.Increment(context.Background(), metrics.WorkerStickyCache, 1,
			metrics.Tag{Key: "task_queue", Value: r.taskQueue}, metrics.Tag{Key: "outcome", Value: note.outcome})
	}
	if r.logger != nil {
		r.logger.Debug("Sticky workflow history cache", "outcome", note.outcome, "reason", note.reason,
			"workflow_id", note.key.workflowID, "run_id", note.key.runID, "worker_id", r.workerID)
	}
}
