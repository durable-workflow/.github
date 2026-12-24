package worker

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/worker/internal/failure"
	"go.durable-workflow.com/sdk/workflow"
)

const workflowTaskPath = "/api/worker/workflow-tasks"

var errWorkflowSlotRetired = errors.New("workflow execution slot is retired")

type workflowFence struct {
	LeaseOwner string `json:"lease_owner"`
	Attempt    int    `json:"workflow_task_attempt"`
}

type workflowHistoryPage struct {
	workflowTurnProjection
	Events []historyEvent `json:"history_events"`
	Next   string         `json:"next_history_page_token"`
}

type replayClock struct {
	Schema string    `json:"schema"`
	Source string    `json:"source"`
	RunID  string    `json:"workflow_run_id"`
	Start  time.Time `json:"started_at"`
}

const redriveReplayClock = "redrive_replayed_started_at"

func (clock replayClock) validFor(runID string) bool {
	return clock.Schema == "durable-workflow.worker-replay-clock/v1" &&
		(clock.Source == "run_started_at" || clock.Source == redriveReplayClock) &&
		clock.RunID == runID && !clock.Start.IsZero()
}

func (clock replayClock) matchesHistory(history []historyEvent) bool {
	start, err := workflowStartLength(history)
	if err != nil {
		return false
	}
	redrive, err := readRedriveStart(history[start-1])
	if err != nil {
		return false
	}
	if redrive == nil {
		return clock.Source != redriveReplayClock
	}
	return clock.Source == redriveReplayClock && clock.RunID == redrive.RunID && clock.Start.Equal(redrive.Anchor)
}

type workflowClaim struct {
	workflowFence
	workflowHistoryPage
	TaskID         string            `json:"task_id"`
	Kind           string            `json:"task_kind"`
	RunID          string            `json:"run_id"`
	Type           string            `json:"workflow_type"`
	LeaseExpires   time.Time         `json:"lease_expires_at"`
	PayloadCodec   string            `json:"payload_codec"`
	Arguments      json.RawMessage   `json:"arguments"`
	ReadyAgeMS     json.RawMessage   `json:"ready_age_ms"`
	Cancellation   json.RawMessage   `json:"cancellation_request"`
	LastSequence   int               `json:"last_history_sequence"`
	Turn           *workflowTaskTurn `json:"workflow_task_turn,omitempty"`
	EffectiveFlags []string          `json:"effective_sdk_behavior_flags,omitempty"`
	Clock          replayClock       `json:"replay_clock"`
	historyBudgetClaim
	Started     time.Time       `json:"started_at"`
	ResumeKind  string          `json:"resume_source_kind"`
	Command     string          `json:"workflow_command_id"`
	TraceOrigin json.RawMessage `json:"observability_context"`
	TraceLinks  json.RawMessage `json:"observability_links"`
	traceParent string

	PatchState *stagedPatchClaim `json:"staged_workflow_patch_state,omitempty"`

	// Sticky execution (sticky_cache.go). A suffix claim's history_events
	// start after history_after_sequence, the boundary this worker reported
	// with its previous completion of the run.
	WorkflowID   string `json:"workflow_id,omitempty"`
	StickyMode   string `json:"sticky_replay_mode,omitempty"`
	HistoryAfter *int   `json:"history_after_sequence,omitempty"`
	HistoryLast  *int   `json:"history_last_sequence,omitempty"`
	// sticky is the claim's complete history for the cache, and stickyKept
	// records that its completion kept the entry.
	sticky     *stickySnapshot
	stickyKept bool
}

// RunOneWorkflow polls for one workflow task and replays its whole history
// from the start. With Config.StickyExecution, the earlier events can come
// from the worker's sticky cache instead of the Server. It supports durable
// timers, remote activities, side effects, signal and condition waits,
// continuation, and parallel wait groups.
func (r *Registration) RunOneWorkflow(ctx context.Context) (bool, error) {
	return r.runOneWorkflow(ctx, ctx, nil)
}

// runOneWorkflow records the claim in task, when task is non-nil, so the
// poll loop can log the task's identity without its error text.
func (r *Registration) runOneWorkflow(pollContext, taskParent context.Context, task *claimedTask) (worked bool, err error) {
	if r == nil || r.http == nil {
		return false, errors.New("worker is not registered")
	}
	if r.workflowSlot != nil && int(r.workflowRetired.Load()) >= cap(r.workflowSlot) {
		return false, errWorkflowSlotRetired
	}
	if err := enterSlot(pollContext, r.workflowSlot); err != nil {
		return false, err
	}
	defer func() { <-r.workflowSlot }()
	if r.closing.Load() {
		return false, errors.New("worker registration is closing")
	}
	if len(r.workflows) == 0 {
		return false, errors.New("worker has no registered workflows")
	}

	poll := struct {
		WorkerID          string `json:"worker_id"`
		TaskQueue         string `json:"task_queue"`
		TimeoutSeconds    int    `json:"timeout_seconds"`
		PollRequestID     string `json:"poll_request_id"`
		RegistrationToken string `json:"registration_token,omitempty"`
	}{WorkerID: r.workerID, TaskQueue: r.taskQueue, TimeoutSeconds: r.pollTimeoutSeconds()}
	var headers []transport.Header
	if r.workflowTrace != nil {
		poll.RegistrationToken = r.token
		headers = append(headers, transport.Header{Name: tracewire.PollHeader, Value: tracewire.PollValue})
	}
	var response struct {
		Task *workflowClaim `json:"task"`
	}
	// Each family keeps one poll open. A claimed task frees the poll for
	// the next free slot while it runs.
	if err := enterSlot(pollContext, r.workflowPoll); err != nil {
		return false, err
	}
	poll.PollRequestID = r.workflowPollRequest.current()
	pollStart := time.Now()
	err = r.pollTransport().Request(pollContext, "poll workflow", http.MethodPost, workflowTaskPath+"/poll", protocolHeader, workflowTurnsProtocol, poll, &response, headers...)
	r.workflowPollRequest.answered(err)
	<-r.workflowPoll
	r.recordPoll(pollContext, "workflow", pollStart, response.Task != nil, err)
	if err != nil {
		return false, err
	}
	claim := response.Task
	if claim == nil {
		return false, nil
	}
	if task != nil {
		task.workflow = claim
	}
	if claim.TaskID == "" || claim.Kind != "workflow" || claim.RunID == "" || claim.Attempt < 1 ||
		claim.LeaseOwner != r.workerID || claim.LeaseExpires.IsZero() {
		return true, &transport.Error{Operation: "poll workflow", Endpoint: r.http.Endpoint(), Code: "invalid_workflow_claim"}
	}
	if err := pollContext.Err(); err != nil {
		return true, err
	}

	r.workflowBusy.Add(1)
	retired := false
	defer func() {
		if !retired {
			r.workflowBusy.Add(-1)
		}
	}()
	// Only a recorded completion that leaves the run open keeps the run's
	// history. A failed, released or unreported task, replay drift and a
	// closed run all drop it.
	defer r.settleStickyClaim(claim)

	var taskContext context.Context
	var cancel context.CancelFunc
	var lease *workflowLease
	if r.localActivities {
		// A local activity renews the lease, so the deadline moves with it.
		taskContext, lease, cancel = newWorkflowLease(taskParent, claim.LeaseExpires)
	} else {
		taskContext, cancel = context.WithDeadline(taskParent, claim.LeaseExpires)
	}
	defer cancel()
	taskContext, finishTrace := r.traceClaim(taskContext, claim)
	if finishTrace != nil {
		defer endWorkflowTrace(finishTrace)
	}
	if r.metrics != nil && taskContext.Err() == nil {
		r.recordReadyAge(taskContext, "workflow", claim.ReadyAgeMS)
		taskStart := time.Now()
		defer func() { r.recordTask(taskContext, "workflow", taskStart, "completed", err) }()
	}
	path := workflowTaskPath + "/" + url.PathEscape(claim.TaskID)
	var replay replayResult
	var abandoned bool
	intercepted := interceptedWorkflowTask(taskContext, r.interceptors, r.workflowTaskInfo(claim), func() error {
		replay, abandoned = r.replayClaim(taskContext, path, claim, lease)
		if replay.err != nil && !replay.workflowReturnedError {
			return replay.err
		}
		return nil
	})
	if intercepted != nil && (replay.err == nil || replay.workflowReturnedError) {
		// An interceptor failed after the core succeeded, or skipped it:
		// record nothing and let the Server retry the task.
		replay = replayResult{err: intercepted}
	}
	if abandoned {
		// The user callback may still be running. No further workflow tasks
		// can use this slot while activity polling and deregistration continue.
		retired = true
		r.workflowRetired.Add(1)
		if task != nil {
			task.retired = true
		}
		attrs := []any{"workflow_type", claim.Type, "run_id", claim.RunID, "worker_id", r.workerID,
			"retired_workflow_slots", 1}
		r.logger.WarnContext(taskParent, "Retired Go workflow execution slot",
			append(attrs, failureAttrs(replay.err)...)...)
		if errors.Is(context.Cause(taskParent), ErrWorkerShutdown) {
			return true, replay.err
		}
	}
	if replay.skipReport {
		return true, replay.err
	}
	report, stop := reportContext(taskParent, claim.LeaseExpires)
	defer stop()
	if err := report.Err(); err != nil {
		return true, errors.Join(replay.err, err)
	}
	if registrationUnknown(replay.err) && !replay.workflowReturnedError {
		return true, replay.err // The Server would refuse a report too.
	}
	if replay.err != nil {
		var unsupported *unsupportedStagedPatch
		if errors.As(replay.err, &unsupported) {
			return true, r.releaseUnsupportedStagedPatch(report, path, claim, unsupported)
		}
		var unsupportedFlag *unsupportedBehaviorFlag
		if errors.As(replay.err, &unsupportedFlag) {
			return true, r.releaseUnsupportedBehaviorFlag(report, path, claim, unsupportedFlag)
		}
		if replay.workflowReturnedError {
			// An error returned by workflow code is the run's outcome.
			// Panics, decode failures and replay drift never reach here:
			// they stay task failures that a fixed worker can resume.
			failure := workflowRunFailure(replay.err)
			replay.command = &workflowCommand{
				Type:          "fail_workflow",
				Exception:     &failure,
				updateCommand: updateCommand{NonRetryable: &failure.NonRetryable},
			}
			if replay.cancelled {
				// Without the marker, the Server takes the error for a failed cleanup.
				replay.command.Failure, replay.err = &interruptedBy{Interruption: "cancellation"}, nil
			}
			if boundary := replay.failedActivity; boundary != nil {
				replay.command.FailedStep, replay.command.FailedActivity = boundary.sequence, boundary.executionID
			}
			refused := r.completeWorkflowTask(report, path, claim, replay)
			if task != nil {
				task.ended = refused == nil
			}
			return true, errors.Join(replay.err, refused)
		}
		refused := r.failWorkflowTask(report, path, claim, replay.err)
		if registrationUnknown(refused) {
			// The worker then only says that it registers again.
			attrs := append([]any{"worker_id", r.workerID}, (&claimedTask{workflow: claim}).attrs()...)
			r.logger.ErrorContext(taskParent, "Go worker task failed", append(attrs, failureAttrs(replay.err)...)...)
		}
		return true, errors.Join(replay.err, refused)
	}
	if replay.command == nil && len(replay.prefix) == 0 {
		// The workflow reached an unresolved durable wait. Acknowledge that
		// it needs more history so the Server can release the claim.
		return true, r.reportWorkflowTaskFailure(report, path, claim, workflowTaskFailure{
			Type: "WorkflowTaskWaitingForHistory", Message: "Workflow task waiting for scheduled history.",
		})
	}
	return true, r.completeWorkflowTask(report, path, claim, replay)
}

func (r *Registration) workflowTaskInfo(claim *workflowClaim) WorkflowTaskInfo {
	return WorkflowTaskInfo{
		Namespace: r.http.Namespace(), TaskQueue: r.taskQueue, WorkerID: r.workerID, TaskID: claim.TaskID,
		RunID: claim.RunID, WorkflowType: claim.Type, Attempt: claim.Attempt, TraceParent: claim.traceParent,
	}
}

func (r *Registration) replayClaim(ctx context.Context, path string, claim *workflowClaim, lease *workflowLease) (replayResult, bool) {
	hasCancellation := len(claim.Cancellation) != 0 && string(claim.Cancellation) != "null"
	handler, registered := r.workflows[claim.Type]
	if !registered {
		return replayResult{err: errors.New("workflow type is not registered"), skipReport: hasCancellation}, false
	}
	clock := claim.Clock
	if !clock.validFor(claim.RunID) {
		return replayResult{err: errors.New("workflow task requires a canonical replay clock"), skipReport: hasCancellation}, false
	}
	input, err := r.payloadReader().handlerArgument(ctx, payload.WorkflowInput, claim.PayloadCodec, claim.Arguments, handler.unitInput)
	if err != nil {
		return replayResult{err: err, skipReport: hasCancellation}, false
	}
	history, err := r.loadClaimHistory(ctx, path, claim)
	if err != nil {
		return replayResult{err: err, skipReport: hasCancellation}, false
	}
	var local *localActivities
	if lease != nil {
		local = &localActivities{registration: r, ctx: ctx, lease: lease, claim: claim, path: path}
	}
	replay := func(history workflowHistoryPage, cancel *cancellationReplay) (replayResult, bool) {
		if !clock.matchesHistory(history.Events) {
			return replayResult{err: errors.New("workflow history does not match its canonical replay clock"), skipReport: hasCancellation}, false
		}
		if err := ctx.Err(); err != nil {
			return replayResult{err: err, skipReport: hasCancellation}, false
		}
		options, err := r.claimReplayOptions(claim, history, cancel)
		if err != nil {
			return replayResult{err: err, skipReport: hasCancellation}, false
		}
		options.watch = newWorkflowWatch(ctx, r.logger, r.warningAfter, claim.Type, claim.RunID)
		options.streamIdentity = claim.Command
		if options.streamIdentity == "" {
			options.streamIdentity = claim.TaskID
		}
		if local != nil {
			options.local = local
		}
		result, abandoned := runWorkflowReplay(ctx, history.Events, clock.Start, input, handler, options)
		if errors.Is(result.err, errLocalClaimLost) || errors.Is(result.err, errLocalCancelled) {
			// The Server's repair reclaims the task; report nothing.
			result.skipReport = true
		}
		return result, abandoned
	}
	scoped := func(history workflowHistoryPage, cancel *cancellationReplay) (replayResult, bool) {
		return r.replayScopes(ctx, path, claim, history, cancel, local, replay)
	}
	if hasCancellation {
		return r.replayCancellationClaim(ctx, path, claim, history, scoped)
	}
	return scoped(history, nil)
}

func (r *Registration) claimReplayOptions(claim *workflowClaim, history workflowHistoryPage, cancel *cancellationReplay) (replayOptions, error) {
	flags, err := history.workflowTurnProjection.liveBehaviorFlags(history.Events, claim.Turn, claim.EffectiveFlags)
	if err != nil {
		return replayOptions{}, err
	}
	if r.stagedPatches && claim.Turn != nil {
		if err := r.checkRecordedStagedPatches(history.Events); err != nil {
			return replayOptions{}, err
		}
	}
	patches, err := r.claimedPatchStates(claim)
	if err != nil {
		return replayOptions{}, err
	}
	budget := claim.historyBudgetClaim.record(claim.LastSequence)
	options := replayOptions{
		payloadLimits: r.payloadLimits, behaviorFlags: flags,
		updateHandlers: r.updates[claim.Type], runID: claim.RunID, taskID: claim.TaskID, taskStarted: claim.Started,
		identity:       workflowcontext.Identity{WorkflowID: claim.WorkflowID, RunID: claim.RunID},
		signalHandlers: r.signals[claim.Type],
		reader:         r.payloadReader(), turns: history.Turns, patchStates: patches, stagedPatchIDs: r.patchIDs, cancellation: cancel,
		historyBudget: &budget,
	}
	if r.logger != nil {
		options.logger = r.logger.With((&claimedTask{workflow: claim}).attrs()...)
		if claim.traceParent != "" {
			options.logger = options.logger.With("trace_id", claim.traceParent[3:35], "trace_parent_span_id", claim.traceParent[36:52])
		}
	}
	return options, nil
}

func (r *Registration) fetchExternalPayload(ctx context.Context, ref transport.ExternalPayloadReference) ([]byte, error) {
	return r.http.FetchExternalPayload(ctx, r.externalPayload, ref)
}

type workflowHistoryResponse struct {
	workflowHistoryPage
	TaskID       string `json:"task_id"`
	Attempt      int    `json:"workflow_task_attempt"`
	LastSequence *int   `json:"last_history_sequence"`
}

// fetchWorkflowHistoryPage reads one page of the claim's history. An empty
// cursor is sent as null, which Native reads from the first event under the
// claim's own snapshot.
func (r *Registration) fetchWorkflowHistoryPage(ctx context.Context, path string, fence workflowFence, cursor string) (workflowHistoryResponse, error) {
	request := struct {
		workflowFence
		Token *string `json:"next_history_page_token"`
	}{workflowFence: fence}
	if cursor != "" {
		request.Token = &cursor
	}
	var page workflowHistoryResponse
	err := r.http.Request(ctx, "get workflow history page", http.MethodPost, path+"/history", protocolHeader, workflowTurnsProtocol, request, &page)
	return page, err
}

func (r *Registration) loadWorkflowHistory(ctx context.Context, path string, claim *workflowClaim) (workflowHistoryPage, error) {
	return r.continueWorkflowHistory(ctx, path, claim, workflowHistoryPage{})
}

// continueWorkflowHistory appends the claim's history pages to history: none
// for a full claim, or the cached prefix for a sticky suffix.
func (r *Registration) continueWorkflowHistory(ctx context.Context, path string, claim *workflowClaim, history workflowHistoryPage) (workflowHistoryPage, error) {
	if err := history.appendPage(claim.workflowHistoryPage, claim); err != nil {
		return workflowHistoryPage{}, err
	}
	for next := claim.Next; next != ""; {
		page, err := r.fetchWorkflowHistoryPage(ctx, path, claim.workflowFence, next)
		if err != nil {
			return workflowHistoryPage{}, err
		}
		if claim.Turn != nil && (page.TaskID != claim.TaskID || page.Attempt != claim.Attempt ||
			page.LastSequence == nil || *page.LastSequence != claim.LastSequence) {
			return workflowHistoryPage{}, errors.New("workflow history page changed the claim snapshot")
		}
		if len(page.Events)+len(page.Turns)+len(page.Inputs) == 0 || page.Next == next {
			return workflowHistoryPage{}, errors.New("workflow history pagination did not advance within the claim")
		}
		if err := history.appendPage(page.workflowHistoryPage, claim); err != nil {
			return workflowHistoryPage{}, err
		}
		next = page.Next
	}
	if len(history.Events) != claim.LastSequence {
		return workflowHistoryPage{}, errors.New("workflow history does not reach the end of the claim")
	}
	return history, nil
}

func (history *workflowHistoryPage) appendPage(page workflowHistoryPage, claim *workflowClaim) error {
	if len(page.Events) > claim.LastSequence-len(history.Events) {
		return errors.New("workflow history pagination did not advance within the claim")
	}
	if claim.Turn == nil {
		if page.Turns != nil || page.Inputs != nil {
			return errors.New("workflow history projection requires a live turn")
		}
	} else {
		if page.Turns == nil || page.Inputs == nil {
			return errors.New("workflow history page is missing logical turn records")
		}
		if len(page.Turns) > claim.Turn.Sequence-len(history.Turns) || len(page.Inputs) > claim.LastSequence-len(history.Inputs) {
			return errors.New("workflow history page crossed a logical claim boundary")
		}
	}
	history.Events = append(history.Events, page.Events...)
	history.Turns = append(history.Turns, page.Turns...)
	history.Inputs = append(history.Inputs, page.Inputs...)
	return nil
}

// Failure types for a run whose workflow returned an error without a
// usable ApplicationError classification.
const (
	workflowFailureType     = "GoWorkflowFailure"
	workflowFailureFallback = "Go workflow failed"
)

// workflowRunFailure maps an error returned by workflow code to the portable
// failure that closes the run. The innermost ApplicationError supplies the
// type, message and details, and a non-retryable decision anywhere in the
// wrap chain is kept. Any other error closes the run as GoWorkflowFailure
// with its error text, or with the SDK's name for an activity timeout or a
// child workflow that closed without an application failure. A saga that failed
// to undo a cancelled run closes it with the error of that compensation.
func workflowRunFailure(err error) failure.Application {
	var saga *workflow.SagaCompensationError
	if errors.As(err, &saga) && len(saga.Failures) != 0 && onlyCancelled(saga.Cause) {
		return workflowRunFailure(saga.Failures[0].Err)
	}
	// The Server trims these characters when it commits the failure.
	const serverWhitespace = " \t\n\r\v\x00"
	report, classified, reportErr := failure.ReportApplication(err)
	report.Type = strings.Trim(report.Type, serverWhitespace)
	report.Message = strings.Trim(report.Message, serverWhitespace)
	if classified && reportErr == nil && report.Type != "" && report.Message != "" {
		return report
	}
	report.Kind, report.Details = "", nil
	report.Type = unclassifiedWorkflowFailureType(err)
	report.Message = strings.Trim(err.Error(), serverWhitespace)
	if report.Message == "" {
		report.Message = workflowFailureFallback
	}
	return report
}

func unclassifiedWorkflowFailureType(err error) string {
	var activity *durableworkflow.ActivityError
	if errors.As(err, &activity) && activity != nil && activity.Cause == nil && activity.TimeoutKind != "" {
		return "ActivityTimedOut"
	}
	var child *durableworkflow.ChildWorkflowError
	if errors.As(err, &child) && child != nil && child.Cause == nil {
		switch child.ClosedReason {
		case durableworkflow.ClosedReasonCancelled, durableworkflow.ClosedReasonCleanupFailed, durableworkflow.ClosedReasonCleanupTimedOut:
			return "ChildWorkflowCancelled"
		case durableworkflow.ClosedReasonTerminated:
			return "ChildWorkflowTerminated"
		case durableworkflow.ClosedReasonTimedOut:
			return "ChildWorkflowTimedOut"
		default:
			return "ChildWorkflowFailed"
		}
	}
	return workflowFailureType
}

func (r *Registration) completeWorkflowTask(ctx context.Context, path string, claim *workflowClaim, replay replayResult) error {
	request := struct {
		workflowFence
		Commands    []workflowCommand `json:"commands"`
		StickyCache *stickyClaim      `json:"sticky_cache,omitempty"`
		messageStreamCompletion
	}{workflowFence: claim.workflowFence, Commands: append([]workflowCommand{}, replay.prefix...), messageStreamCompletion: replay.messages}
	if replay.command != nil {
		request.Commands = append(request.Commands, *replay.command)
	}
	if err := r.prepareWorkflowCommands(request.Commands); err != nil {
		return errors.Join(err, r.failWorkflowTask(ctx, path, claim, err))
	}
	request.StickyCache = r.stickyCompletionClaim(claim, request.Commands)
	if err := r.uploadWorkflowResults(ctx, claim, request.Commands); err != nil {
		return err
	}
	var body any = request
	if r.payloadCodec.Protector != nil || len(replay.prefix) != 0 || (replay.command != nil && replay.command.Exception != nil) {
		frame, err := json.Marshal(request)
		if err != nil {
			return err
		}
		limit := r.payloadLimits.completion()
		for len(frame) > limit && refuseLargestUpdate(request.Commands) {
			frame, err = json.Marshal(request)
			if err != nil {
				return err
			}
		}
		if len(frame) > limit {
			fault := &workflowPayloadTooLarge{part: "workflow task completion", bytes: len(frame), limit: limit}
			return errors.Join(fault, r.failWorkflowTask(ctx, path, claim, fault))
		}
		body = json.RawMessage(frame)
	}
	const operation = "complete workflow task"
	var receipt workflowCompletionReceipt
	retried := false
	// Native matches a repeated request to the recorded completion, so keep
	// the sealed frames and references from the first report.
	err := r.deliverReport(ctx, operation, (&claimedTask{workflow: claim}).attrs(), func(ctx context.Context, repeated bool) error {
		retried = repeated
		receipt = workflowCompletionReceipt{}
		return r.http.Request(ctx, operation, http.MethodPost, path+"/complete", protocolHeader, workflowTurnsProtocol, body, &receipt)
	})
	if released, releaseErr := r.releasePromotedContinuation(ctx, path, claim, request.Commands, err); released {
		return releaseErr
	}
	if err != nil {
		return errors.Join(err, r.failRefusedCompletion(ctx, path, claim, err))
	}
	confirmed := receipt.Recorded || (retried && receipt.Reason == "already_completed")
	if receipt.TaskID != claim.TaskID || receipt.RunID != claim.RunID || receipt.Attempt != claim.Attempt || receipt.Outcome != "completed" || !confirmed {
		return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_workflow_receipt"}
	}
	if claim.sticky != nil && stickyRunClosed(receipt.RunStatus) {
		claim.sticky.closed = true
	}
	claim.stickyKept = request.StickyCache != nil && !claim.sticky.closed
	return nil
}

// refuseLargestUpdate replaces the update result that takes the most room in
// an oversized completion. That caller gets an error, and the workflow goes on.
func refuseLargestUpdate(commands []workflowCommand) bool {
	largest := -1
	for index, command := range commands {
		if command.Type == "complete_update" && (largest < 0 || len(command.Result.Blob) > len(commands[largest].Result.Blob)) {
			largest = index
		}
	}
	if largest < 0 {
		return false
	}
	commands[largest] = *oversizedUpdateResult(commands[largest].UpdateID)
	return true
}

type workflowCompletionReceipt struct {
	TaskID    string `json:"task_id"`
	RunID     string `json:"run_id"`
	RunStatus string `json:"run_status"`
	Attempt   int    `json:"workflow_task_attempt"`
	Outcome   string `json:"outcome"`
	Recorded  bool   `json:"recorded"`
	Reason    string `json:"reason"`
}

func retryTerminalReport(ctx context.Context, err error) bool {
	var refusal *transport.Error
	if ctx.Err() != nil || !errors.As(err, &refusal) {
		return false
	}
	if refusal.StatusCode == http.StatusServiceUnavailable {
		return waitForReportRetry(ctx, 0, err)
	}
	return (refusal.StatusCode == 0 && refusal.Code == "request_failed") ||
		(refusal.StatusCode >= 200 && refusal.StatusCode < 300 && refusal.Code == "response_read_failed")
}

type workflowTaskFailure struct {
	Type       string `json:"type"`
	Message    string `json:"message"`
	Reason     string `json:"reason,omitempty"`
	Sequence   int    `json:"sequence,omitempty"`
	StackTrace string `json:"stack_trace,omitempty"`
}

func (r *Registration) failWorkflowTask(ctx context.Context, path string, claim *workflowClaim, fault error) error {
	// Keep the protocol's type and message independent of application data.
	// The original fault remains available in diagnostics and to the caller.
	failure := workflowTaskFailure{
		Type: "GoWorkflowTaskFailure", Message: "Go workflow task failed", StackTrace: fault.Error(),
	}
	var mismatch *ShapeMismatch
	if errors.As(fault, &mismatch) {
		failure.Reason = mismatch.Reason
		failure.Message = "Go workflow command does not match history"
		failure.Sequence = mismatch.HistorySequence
	}
	var entryFailure *handlerInputError
	if errors.As(fault, &entryFailure) {
		failure.Type = "GoWorkflowPayloadDecodeFailure"
		failure.Message = "Go workflow entry arguments could not be decoded"
		failure.Reason = "payload_type_mismatch"
	}
	var decodeFailure *workflowHistoryDecodeError
	if errors.As(fault, &decodeFailure) {
		failure.Type = "GoWorkflowPayloadDecodeFailure"
		failure.Message = "Go workflow history payload could not be decoded"
		failure.Reason = decodeFailure.reason
		failure.Sequence = decodeFailure.sequence
	}
	var unavailable *updateHandlerUnavailable
	if errors.As(fault, &unavailable) {
		failure.Type = "GoWorkflowUpdateHandlerUnavailable"
		failure.Message = "Go workflow update handler is not registered"
		failure.Reason = updateHandlerUnavailableReason
		failure.Sequence = unavailable.sequence
	}
	var panicFailure *workflowPanicError
	if errors.As(fault, &panicFailure) {
		failure.Message = "Go workflow handler panicked"
		failure.StackTrace += "\n" + panicFailure.stack
	}
	var oversized *workflowPayloadTooLarge
	if errors.As(fault, &oversized) {
		failure.Message = "Go workflow payload exceeds the Server limit"
		failure.Reason = "payload_too_large"
	}
	var signalFault *signalHandlerFault
	if errors.As(fault, &signalFault) {
		failure.Type = "GoWorkflowSignalHandlerFailure"
		failure.Message = "Go workflow signal handler failed"
		failure.Reason = "signal_handler_failed"
		failure.Sequence = signalFault.sequence
		failure.StackTrace = boundedHandlerText(fault.Error(), 4096)
	}
	if causeReaderRequired(fault) {
		failure.Type = "GoWorkflowCauseReaderRequired"
		failure.Message = "The Server refused this worker a workflow history page that retains activity failure causes"
		failure.Reason = causeReaderRequiredReason
	}
	return r.reportWorkflowTaskFailure(ctx, path, claim, failure)
}

func (r *Registration) reportWorkflowTaskFailure(ctx context.Context, path string, claim *workflowClaim, failure workflowTaskFailure) error {
	request := struct {
		workflowFence
		Failure workflowTaskFailure `json:"failure"`
	}{
		workflowFence: claim.workflowFence,
		Failure:       failure,
	}
	const operation = "fail workflow task"
	return r.deliverReport(ctx, operation, (&claimedTask{workflow: claim}).attrs(), func(ctx context.Context, _ bool) error {
		var receipt json.RawMessage
		return r.http.Request(ctx, operation, http.MethodPost, path+"/fail", protocolHeader, workflowTurnsProtocol, request, &receipt)
	})
}

func (r *Registration) releaseUnsupportedStagedPatch(ctx context.Context, path string, claim *workflowClaim, patch *unsupportedStagedPatch) error {
	type incompatibility struct {
		workflowTaskFailure
		ChangeID        string `json:"change_id"`
		RecordedVersion int    `json:"recorded_version"`
	}
	request := struct {
		workflowFence
		RegistrationToken string          `json:"registration_token"`
		Failure           incompatibility `json:"failure"`
	}{
		workflowFence: claim.workflowFence, RegistrationToken: r.token,
		Failure: incompatibility{
			workflowTaskFailure: workflowTaskFailure{
				Type: "worker_incompatibility", Message: "Worker lacks support for this patch.", Reason: unsupportedStagedPatchReason,
			},
			ChangeID: patch.changeID, RecordedVersion: patch.version,
		},
	}
	return r.releaseIncompatibleWorkflowTask(ctx, path, claim, request, unsupportedStagedPatchReason)
}

func (r *Registration) releaseUnsupportedBehaviorFlag(ctx context.Context, path string, claim *workflowClaim, flag *unsupportedBehaviorFlag) error {
	if claim.Turn == nil || claim.Turn.Sequence != flag.turn {
		return errors.New("unsupported SDK behavior flag does not identify the claimed turn")
	}
	type incompatibility struct {
		FlagID       string `json:"flag_id"`
		TurnSequence int    `json:"turn_sequence"`
	}
	request := struct {
		workflowFence
		RegistrationToken string          `json:"registration_token"`
		Incompatibility   incompatibility `json:"sdk_behavior_flag_incompatibility"`
	}{
		workflowFence: claim.workflowFence, RegistrationToken: r.token,
		Incompatibility: incompatibility{FlagID: flag.id, TurnSequence: claim.Turn.Sequence},
	}
	return r.releaseIncompatibleWorkflowTask(ctx, path, claim, request, "unsupported_sdk_behavior_flag")
}

func (r *Registration) releaseIncompatibleWorkflowTask(ctx context.Context, path string, claim *workflowClaim, request any, reason string) error {
	var receipt struct {
		TaskID   string `json:"task_id"`
		RunID    string `json:"run_id"`
		Attempt  int    `json:"workflow_task_attempt"`
		Outcome  string `json:"outcome"`
		Recorded bool   `json:"recorded"`
		Reason   string `json:"reason"`
	}
	const operation = "release workflow task"
	if err := r.http.Request(ctx, operation, http.MethodPost, path+"/fail", protocolHeader, workflowTurnsProtocol, request, &receipt); err != nil {
		return err
	}
	if receipt.TaskID != claim.TaskID || receipt.RunID != claim.RunID || receipt.Attempt != claim.Attempt ||
		receipt.Outcome != "released" || !receipt.Recorded || receipt.Reason != reason {
		return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_workflow_release_receipt"}
	}
	return nil
}
