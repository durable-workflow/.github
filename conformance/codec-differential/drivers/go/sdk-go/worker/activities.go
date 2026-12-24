package worker

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"runtime/debug"
	"strings"
	"time"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/worker/internal/failure"
)

type activityClaim struct {
	TaskID        string          `json:"task_id"`
	ExecutionID   string          `json:"activity_execution_id"`
	AttemptNumber int             `json:"attempt_number"`
	AttemptID     string          `json:"activity_attempt_id"`
	LeaseOwner    string          `json:"lease_owner"`
	WorkflowID    string          `json:"workflow_id"`
	RunID         string          `json:"run_id"`
	Namespace     string          `json:"namespace"`
	WorkflowType  string          `json:"workflow_type"`
	LeaseExpires  time.Time       `json:"lease_expires_at"`
	Type          string          `json:"activity_type"`
	PayloadCodec  string          `json:"payload_codec"`
	Arguments     json.RawMessage `json:"arguments"`
	ReadyAgeMS    json.RawMessage `json:"ready_age_ms"`
	TraceOrigin   json.RawMessage `json:"observability_context"`
	traceParent   string
	Deadlines     activityDeadlines `json:"deadlines"`
	// AdmissionRequired marks a provisional delivery, which the worker
	// admits before the callback runs (activity_delivery_release_v1).
	AdmissionRequired bool `json:"admission_required"`
	// WorkerSession is the session Native admitted the attempt to, with
	// this worker as its holder.
	WorkerSession *claimedWorkerSession `json:"worker_session"`
	TaskQueue     string                `json:"task_queue"`
	// LastHeartbeatDetails and LastHeartbeatAt carry the last heartbeat of
	// an earlier attempt to a worker that declared
	// activity_heartbeat_resume. They are nil when absent.
	LastHeartbeatDetails json.RawMessage `json:"last_heartbeat_details"`
	LastHeartbeatAt      json.RawMessage `json:"last_heartbeat_at"`
}

type activityDeadlines struct {
	StartToClose    time.Time `json:"start_to_close"`
	ScheduleToClose time.Time `json:"schedule_to_close"`
}

var errActivityLeaseExpiredBeforeReport = errors.New("activity lease expired before reporting")

type avroEnvelope struct {
	Codec    string          `json:"codec"`
	Blob     string          `json:"blob,omitempty"`
	External json.RawMessage `json:"external_payload,omitempty"`
}

// RunOneActivity polls for one activity and records its result. It returns
// false when the poll is empty.
//
// The Server reserves the activity for this worker, and the callback runs only
// after the worker admits it. If ctx ends before the reply arrives, the worker
// releases the delivery and returns an error wrapping
// ErrActivityDeliveryAbandoned, and the activity goes back to its queue without
// an attempt or a retry.
//
// While the Server can't be reached, RunOneActivity sends the result again
// until the activity's lease ends. If ctx ends, it gives up within 5 seconds.
func (r *Registration) RunOneActivity(ctx context.Context) (bool, error) {
	return r.runOneActivity(ctx, ctx, nil, nil)
}

// runOneActivity records the claim in task, when task is non-nil, so the
// poll loop can log the task's identity without its error text.
func (r *Registration) runOneActivity(pollContext, taskContext context.Context, abandon <-chan struct{}, task *claimedTask) (worked bool, err error) {
	if r == nil || r.http == nil {
		return false, errors.New("worker is not registered")
	}
	if err := enterSlot(pollContext, r.activitySlot); err != nil {
		return false, err
	}
	defer func() { <-r.activitySlot }()
	if r.closing.Load() {
		return false, errors.New("worker registration is closing")
	}
	if len(r.activities) == 0 {
		return false, errors.New("worker has no registered activities")
	}

	poll := struct {
		WorkerID          string `json:"worker_id"`
		TaskQueue         string `json:"task_queue"`
		TimeoutSeconds    int    `json:"timeout_seconds"`
		PollRequestID     string `json:"poll_request_id"`
		RegistrationToken string `json:"registration_token,omitempty"`
	}{WorkerID: r.workerID, TaskQueue: r.taskQueue, TimeoutSeconds: r.pollTimeoutSeconds()}
	var headers []transport.Header
	if r.activityTrace {
		poll.RegistrationToken = r.token
		headers = append(headers, transport.Header{Name: tracewire.PollHeader, Value: tracewire.PollValue})
	}
	if r.avroJSONArguments {
		// The token names the registration that asked for Avro JSON
		// arguments; the transport converts them back to binary.
		poll.RegistrationToken = r.token
	}
	var response struct {
		Task *activityClaim `json:"task"`
	}
	if err := enterSlot(pollContext, r.activityPoll); err != nil {
		return false, err
	}
	poll.PollRequestID = r.activityPollRequest.current()
	pollStart := time.Now()
	err = r.pollTransport().Request(pollContext, "poll activity", http.MethodPost, "/api/worker/activity-tasks/poll", protocolHeader, protocolVersion, poll, &response, headers...)
	r.activityPollRequest.answered(err)
	<-r.activityPoll
	r.recordPoll(pollContext, "activity", pollStart, response.Task != nil, err)
	if err != nil {
		return false, err
	}
	claim := response.Task
	if claim == nil {
		return false, nil
	}
	if task != nil {
		task.activity = claim
	}
	if claim.TaskID == "" || claim.AttemptID == "" || claim.LeaseOwner != r.workerID || claim.LeaseExpires.IsZero() {
		return true, &transport.Error{Operation: "poll activity", Endpoint: r.http.Endpoint(), Code: "invalid_activity_claim"}
	}
	// An inconsistent checkpoint refuses the attempt before its callback
	// runs, as in the PHP, Python and Rust SDKs. Its lease expires and the
	// Server offers it again.
	resume, err := claim.heartbeatResume(r.http.Namespace(), r.taskQueue)
	if err != nil {
		return true, &transport.Error{Operation: "poll activity", Endpoint: r.http.Endpoint(), Code: "invalid_activity_heartbeat_resume"}
	}
	if claim.AdmissionRequired {
		// A provisional delivery runs only after admission. A stopping
		// worker releases it instead. Once admitted, it runs even if the
		// worker began stopping meanwhile, like any claimed attempt.
		if err := r.settleActivityDelivery(pollContext, taskContext, claim); err != nil {
			return true, err
		}
	} else if err := pollContext.Err(); err != nil {
		return true, err
	}
	if !time.Now().Before(claim.LeaseExpires) {
		return true, errors.Join(context.DeadlineExceeded, ErrActivityWorkerLost)
	}
	if r.activityTrace && claim.RunID != "" && strings.EqualFold(claim.Namespace, r.http.Namespace()) {
		claim.traceParent = r.traceCapability.Origin(claim.TraceOrigin)
	}

	r.activityBusy.Add(1)
	retired := false
	defer func() {
		if !retired {
			r.activityBusy.Add(-1)
		}
	}()

	handler, registered := r.activities[claim.Type]
	executionContext, endExecution := claim.executionContext(taskContext)
	defer endExecution()
	activityContext, cancelActivity := context.WithCancelCause(executionContext)
	defer cancelActivity(nil)
	if err := activityContext.Err(); err != nil {
		return true, errors.Join(err, context.Cause(activityContext))
	}
	outcome := "completed"
	if r.metrics != nil {
		r.recordReadyAge(taskContext, "activity", claim.ReadyAgeMS)
		taskStart := time.Now()
		defer func() { r.recordTask(taskContext, "activity", taskStart, outcome, err) }()
	}
	var result []byte
	var failed error
	leaseExpires := claim.LeaseExpires
	// A session the activity asked to close is closed once the callback
	// returns, before the outcome is reported, so the run's next task can't
	// schedule an activity into it first.
	activityContext, endSession := r.beginSessionActivity(activityContext, claim)
	defer endSession()
	if registered {
		activityContext = withActivityLogger(activityContext, r.logger, claim)
		info := ActivityInfo{
			TaskID: claim.TaskID, ExecutionID: claim.ExecutionID, AttemptID: claim.AttemptID,
			AttemptNumber: claim.AttemptNumber, WorkflowID: claim.WorkflowID, RunID: claim.RunID, WorkerID: claim.LeaseOwner,
		}
		if claim.WorkerSession != nil {
			info.WorkerSessionID = claim.WorkerSession.ID
		}
		activityContext = context.WithValue(activityContext, activityInfoKey{}, info)
		if resume != nil {
			activityContext = context.WithValue(activityContext, activityHeartbeatResumeKey{}, resume)
		}
		heartbeats := make(chan activityHeartbeatRequest)
		activityContext = context.WithValue(activityContext, activityHeartbeatKey{}, activityHeartbeats{
			activity: activityContext, fence: claim.fence(), requests: heartbeats,
			maxBytes: r.payloadLimits.payload(), protected: r.payloadCodec.Protector != nil, detailsLeftOut: r.leaveOutHeartbeatDetails,
		})
		stopObservation := r.watchActivity(activityContext, claim, cancelActivity, heartbeats)
		var stopped bool
		result, failed, stopped = waitForActivityCallback(activityContext, handler, claim, r.payloadReader(), abandon, r.interceptors, r.activityAttemptInfo(claim))
		watch := stopObservation()
		leaseExpires = watch.leaseExpires
		observed := watch.stop
		if !stopped {
			retired = true
			r.activityRetired.Store(true)
			if task != nil {
				task.retired = true
			}
			attrs := []any{"activity_type", claim.Type, "task_id", claim.TaskID, "worker_id", r.workerID,
				"retired_activity_slots", 1}
			r.logger.WarnContext(taskContext, "Retired Go activity execution slot",
				append(attrs, failureAttrs(context.Cause(activityContext))...)...)
			return true, errActivitySlotRetired
		}
		if observed.requestID != "" {
			outcome = "cancelled"
			return true, r.acknowledgeActivityStop(taskContext, claim, observed)
		}
		if observed.cause != nil {
			return true, observed.cause
		}
	} else {
		failed = &durableworkflow.ApplicationError{
			Type: "ActivityNotRegistered", Message: "The activity type is not registered", NonRetryable: true,
		}
	}
	var timeout *ActivityTimeoutError
	if errors.As(context.Cause(activityContext), &timeout) {
		return true, timeout
	}
	var referenceFailure *payloadReferenceReadError
	if errors.As(failed, &referenceFailure) {
		return true, failed
	}

	endSession()
	report, stopReport := reportContext(taskContext, leaseExpires)
	defer stopReport()
	if err := report.Err(); err != nil {
		return true, fmt.Errorf("%w: %w", errActivityLeaseExpiredBeforeReport, errors.Join(err, failed))
	}
	if failed != nil {
		outcome = "failed"
		return true, r.failActivity(report, claim, failed, activityContext.Err() != nil)
	}
	return true, r.completeActivity(report, claim, result)
}

func (r *Registration) completeActivity(ctx context.Context, claim *activityClaim, result []byte) error {
	envelope := avroEnvelope{Codec: "avro", Blob: base64.StdEncoding.EncodeToString(result)}
	request := struct {
		AttemptID  string       `json:"activity_attempt_id"`
		LeaseOwner string       `json:"lease_owner"`
		Result     avroEnvelope `json:"result"`
	}{
		AttemptID: claim.AttemptID, LeaseOwner: claim.LeaseOwner,
		Result: envelope,
	}
	if !r.offloadsResults() {
		return r.recordActivity(ctx, claim, "complete", "completed", request)
	}

	sealed := envelope.Blob
	if r.payloadCodec.Protector != nil {
		var err error
		sealed, err = r.payloadCodec.Commit(payload.Context{Namespace: r.namespace, Boundary: payload.ActivityResult}, envelope.Blob)
		if err != nil {
			return err
		}
	}
	request.Result = avroEnvelope{Codec: envelope.Codec, Blob: sealed}
	body, err := json.Marshal(request)
	if err != nil {
		return err
	}
	limit := r.payloadLimits.payload()
	storage := r.payloadStorage.Storage
	if r.payloadStorage.AvailableFor(r.namespace) && storage.ThresholdBytes != nil && *storage.ThresholdBytes >= 0 &&
		(int64(len(sealed)) > *storage.ThresholdBytes || len(body) > limit) {
		if claim.Namespace == "" || !strings.EqualFold(claim.Namespace, r.namespace) {
			return r.http.WrapError("upload activity result", "invalid_activity_claim", nil)
		}
		var reference json.RawMessage
		err := r.deliverReport(ctx, "upload activity result", (&claimedTask{activity: claim}).attrs(), func(ctx context.Context, _ bool) (err error) {
			reference, err = r.http.UploadExternalActivityResult(ctx, storage.Transport, sealed,
				transport.ActivityUploadFence{TaskID: claim.TaskID, AttemptID: claim.AttemptID, Owner: claim.LeaseOwner})
			return err
		})
		if err != nil {
			return err
		}
		request.Result = avroEnvelope{Codec: envelope.Codec, External: reference}
		body, err = json.Marshal(request)
		if err != nil {
			return err
		}
	} else if len(sealed) > limit {
		return &workflowPayloadTooLarge{part: string(payload.ActivityResult), bytes: len(sealed), limit: limit}
	}
	if len(body) > limit {
		return &workflowPayloadTooLarge{part: "activity completion", bytes: len(body), limit: limit}
	}
	// The report may be sent again. Reuse the sealed frame and exact body.
	return r.recordActivity(ctx, claim, "complete", "completed", json.RawMessage(body))
}

func waitForActivityCallback(ctx context.Context, handler registeredHandler[context.Context], claim *activityClaim, reader replayPayloadReader, abandon <-chan struct{},
	chain []Interceptor, info ActivityAttemptInfo) ([]byte, error, bool) {
	if abandon == nil {
		result, err := invokeActivity(ctx, handler, claim, reader, chain, info)
		return result, err, true
	}
	type outcome struct {
		result []byte
		err    error
	}
	done := make(chan outcome, 1)
	go func() {
		result, err := invokeActivity(ctx, handler, claim, reader, chain, info)
		done <- outcome{result: result, err: err}
	}()
	select {
	case selected := <-done:
		return selected.result, selected.err, true
	case <-abandon:
		select {
		case selected := <-done:
			return selected.result, selected.err, true
		default:
			return nil, nil, false
		}
	}
}

func invokeActivity(ctx context.Context, handler registeredHandler[context.Context], claim *activityClaim, reader replayPayloadReader,
	chain []Interceptor, info ActivityAttemptInfo) (result []byte, err error) {
	defer func() {
		if value := recover(); value != nil {
			result, err = nil, activityPanic(value)
		}
	}()
	err = interceptedActivity(ctx, chain, info, func(ctx context.Context) (err error) {
		// Interceptors see a callback panic as the attempt's failure.
		defer func() {
			if value := recover(); value != nil {
				err = activityPanic(value)
			}
		}()
		argument, err := reader.handlerArgument(ctx, payload.ActivityInput, claim.PayloadCodec, claim.Arguments, false)
		if err != nil {
			return &handlerInputError{cause: err}
		}
		result, err = handler.call(ctx, argument)
		return err
	})
	if err != nil {
		return nil, err
	}
	return result, nil
}

func activityPanic(value any) error {
	message := fmt.Sprint(value)
	if strings.TrimSpace(message) == "" {
		message = "Go activity panicked"
	}
	return &durableworkflow.ApplicationError{
		Type: "GoActivityPanic", Message: message,
		Details: map[string]string{"stack": string(debug.Stack())},
	}
}

func (r *Registration) activityAttemptInfo(claim *activityClaim) ActivityAttemptInfo {
	return ActivityAttemptInfo{
		ActivityInfo: ActivityInfo{
			TaskID: claim.TaskID, ExecutionID: claim.ExecutionID, AttemptID: claim.AttemptID,
			AttemptNumber: claim.AttemptNumber, WorkflowID: claim.WorkflowID, RunID: claim.RunID, WorkerID: claim.LeaseOwner,
		},
		Namespace: r.http.Namespace(), TaskQueue: r.taskQueue, ActivityType: claim.Type,
		WorkflowType: claim.WorkflowType, TraceParent: claim.traceParent,
	}
}

// classifyActivityFailure also reports whether the failure's own
// ApplicationError supplied the report, which is when causes may follow it.
func classifyActivityFailure(failed error) (report failure.Application, classified, applicationReport bool) {
	var codecKind string
	switch failed.(type) {
	case *handlerInputError:
		codecKind = "decode_failure"
	case *handlerOutputError:
		codecKind = "malformed_output"
	}
	if codecKind != "" {
		return failure.Application{
			Type: "ActivityCodecError", Message: failed.Error(), NonRetryable: true, Kind: codecKind,
		}, true, false
	}
	report, classified, err := failure.ReportApplication(failed)
	if err != nil || !classified {
		message := failed.Error()
		if strings.TrimSpace(message) == "" {
			message = "Go activity failed"
		}
		report.Type, report.Message = "GoActivityFailure", message
		return report, classified, false
	}
	return report, classified, true
}

func (r *Registration) failActivity(ctx context.Context, claim *activityClaim, failed error, interrupted bool) error {
	protected := r.payloadCodec.Protector != nil
	report, classified, applicationReport := classifyActivityFailure(failed)
	if protected && report.Details != nil {
		report.Details = nil
		r.leaveOutDetails()
	}
	if interrupted && !classified {
		lost := &durableworkflow.ApplicationError{
			Type: "worker_lost", Message: "The worker stopped before the activity produced an outcome",
		}
		if !protected {
			lost.Details = map[string]string{"reason": "worker_lost", "cause": "worker_shutdown"}
		}
		release, _, err := failure.ReportApplication(lost)
		if err != nil {
			return err
		}
		report = release
	}
	if applicationReport {
		report.Causes = failure.Bound(failure.PortableChain(failed), r.failureCauses)
	}
	request := struct {
		AttemptID  string              `json:"activity_attempt_id"`
		LeaseOwner string              `json:"lease_owner"`
		Failure    failure.Application `json:"failure"`
	}{AttemptID: claim.AttemptID, LeaseOwner: claim.LeaseOwner, Failure: report}
	receipt := activityReceipt{refusal: &activityReceiptRefusal{}}
	err := r.recordActivityReceipt(ctx, claim, "fail", "failed", request, &receipt)
	if request.Failure.Causes != nil && r.resendWithoutCauses(ctx, claim, err, *receipt.refusal) {
		// The Server recorded nothing. Report the same failure without
		// the list; the top-level values alone decide retry.
		request.Failure.Causes = nil
		err = r.recordActivityReceipt(ctx, claim, "fail", "failed", request, &receipt)
	}
	if err == nil && !interrupted && r.logger != nil {
		attrs := append((&claimedTask{activity: claim}).attrs(), "worker_id", r.workerID, "attempt", claim.AttemptNumber)
		message := "Go activity failed and isn't retried"
		if receipt.NextAttemptAt != nil {
			message = "Go activity failed and runs again"
			attrs = append(attrs, "next_attempt_at", *receipt.NextAttemptAt)
			if receipt.MaxAttempts != nil {
				attrs = append(attrs, "max_attempts", *receipt.MaxAttempts)
			}
		}
		r.logger.WarnContext(ctx, message, append(attrs, failureAttrs(failed)...)...)
	}
	return err
}

// activityReceiptRefusal keeps the rule and path of a refused report. Cause
// text is never read from a refusal.
type activityReceiptRefusal struct {
	Rule string `json:"rule"`
	Path string `json:"path"`
}

type activityReceipt struct {
	TaskID    string `json:"task_id"`
	AttemptID string `json:"activity_attempt_id"`
	Outcome   string `json:"outcome"`
	Recorded  bool   `json:"recorded"`
	// NextAttemptAt is set when a failed activity runs again, and MaxAttempts
	// when its attempts have a limit.
	NextAttemptAt *time.Time `json:"next_attempt_at"`
	MaxAttempts   *int       `json:"max_attempts"`
	refusal       *activityReceiptRefusal
	closed        closedActivityAttempt
}

// closedActivityAttempt is what a stale_attempt refusal says about the
// attempt that a report names.
type closedActivityAttempt struct {
	TaskID         string `json:"task_id"`
	AttemptID      string `json:"activity_attempt_id"`
	LeaseOwner     string `json:"lease_owner"`
	ActivityStatus string `json:"activity_status"`
	AttemptStatus  string `json:"attempt_status"`
	TaskStatus     string `json:"task_status"`
}

// alreadyCompleted reports whether the Server refused a repeated completion
// because it had recorded the first one, whose answer was lost. Any other
// refusal means that something else closed the attempt. The refusal of a
// repeated failure doesn't say how the attempt ended, so it stays an error.
func (receipt *activityReceipt) alreadyCompleted(claim *activityClaim, err error) bool {
	var refused *transport.Error
	return errors.As(err, &refused) && refused.StatusCode == http.StatusConflict && refused.Code == "stale_attempt" &&
		receipt.closed == closedActivityAttempt{
			TaskID: claim.TaskID, AttemptID: claim.AttemptID, LeaseOwner: claim.LeaseOwner,
			ActivityStatus: "completed", AttemptStatus: "completed", TaskStatus: "completed",
		}
}

func (receipt *activityReceipt) DecodeRefusal(_ int, body []byte) {
	_ = json.Unmarshal(body, &receipt.closed)
	if receipt.refusal != nil {
		_ = json.Unmarshal(body, receipt.refusal)
	}
}

// resendWithoutCauses reports whether a refusal of a report that carried
// causes leaves nothing recorded, so the same failure can be sent again
// without them: no reader on the queue (409), or a list the Server would
// not admit (422), which is an encoding bug in this SDK.
func (r *Registration) resendWithoutCauses(ctx context.Context, claim *activityClaim, err error, refusal activityReceiptRefusal) bool {
	var refused *transport.Error
	if !errors.As(err, &refused) {
		return false
	}
	attrs := append((&claimedTask{activity: claim}).attrs(), "worker_id", r.workerID)
	switch {
	case refused.StatusCode == http.StatusConflict && refused.Code == failure.ReasonReaderUnavailable:
		if r.logger != nil {
			r.logger.InfoContext(ctx, "No workflow worker on the queue reads activity failure causes; reporting the failure without them", attrs...)
		}
		return true
	case refused.StatusCode == http.StatusUnprocessableEntity && refused.Code == failure.ReasonInvalid:
		if r.logger != nil {
			r.logger.ErrorContext(ctx, "The Server refused this worker's activity failure causes; reporting the failure without them",
				append(attrs, "rule", refusal.Rule, "path", refusal.Path)...)
		}
		return true
	}
	return false
}

func (r *Registration) recordActivity(ctx context.Context, claim *activityClaim, action, outcome string, request any) error {
	return r.recordActivityReceipt(ctx, claim, action, outcome, request, &activityReceipt{})
}

func (r *Registration) recordActivityReceipt(ctx context.Context, claim *activityClaim, action, outcome string, request any, receipt *activityReceipt) error {
	operation := action + " activity"
	path := "/api/worker/activity-tasks/" + url.PathEscape(claim.TaskID) + "/" + action
	return r.deliverReport(ctx, operation, (&claimedTask{activity: claim}).attrs(), func(ctx context.Context, repeated bool) error {
		*receipt = activityReceipt{refusal: receipt.refusal}
		err := r.http.Request(ctx, operation, http.MethodPost, path, protocolHeader, protocolVersion, request, receipt)
		if repeated && outcome == "completed" && receipt.alreadyCompleted(claim, err) {
			return nil
		}
		if err != nil {
			return err
		}
		if receipt.TaskID != claim.TaskID || receipt.AttemptID != claim.AttemptID || !receipt.Recorded || receipt.Outcome != outcome {
			return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_activity_receipt"}
		}
		return nil
	})
}
