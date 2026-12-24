package worker

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/payload"
)

const queryTaskPath = "/api/worker/query-tasks"

// staleQueryPollDelay passes before the next query poll of a worker whose
// registration doesn't count any more.
const staleQueryPollDelay = time.Second

var errQuerySlotRetired = errors.New("query execution slot is retired")
var errQueryResultTooLarge = errors.New("query result exceeds payload limit")

type queryFailure struct {
	Type    string `json:"type"`
	Reason  string `json:"reason"`
	Message string `json:"message"`
	cause   error
}

func newQueryFailure(reason, message string, cause error) *queryFailure {
	return &queryFailure{Type: "GoQueryFailure", Reason: reason, Message: message, cause: cause}
}

func (err *queryFailure) Error() string { return err.Message }
func (err *queryFailure) Unwrap() error { return err.cause }

type queryFence struct {
	LeaseOwner string `json:"lease_owner"`
	Attempt    int    `json:"query_task_attempt"`
}

type queryClaim struct {
	queryFence
	workflowObservation
	ID             string          `json:"query_task_id"`
	Name           string          `json:"query_name"`
	QueryArguments json.RawMessage `json:"query_arguments"`
	Deadline       time.Time       `json:"query_deadline_at"`
	Lease          time.Time       `json:"lease_expires_at"`
	Namespace      string          `json:"namespace"`
	Queue          string          `json:"task_queue"`
	Protected      *protectedQuery `json:"protected_query"`
}

// RunOneQuery polls one query, observes its frozen history, and reports its result.
func (r *Registration) RunOneQuery(ctx context.Context) (bool, error) {
	return r.runOneQuery(ctx, ctx, nil)
}

func (r *Registration) runOneQuery(pollContext, taskParent context.Context, claimed *claimedTask) (worked bool, err error) {
	if r == nil || r.http == nil {
		return false, errors.New("worker is not registered")
	}
	if err := enterSlot(pollContext, r.querySlot); err != nil {
		return false, err
	}
	defer func() { <-r.querySlot }()
	if r.closing.Load() {
		return false, errors.New("worker registration is closing")
	}
	if r.queryRetired {
		return false, errQuerySlotRetired
	}
	if len(r.queries) == 0 {
		return false, errors.New("worker has no registered queries")
	}
	request := struct {
		WorkerID       string `json:"worker_id"`
		TaskQueue      string `json:"task_queue"`
		TimeoutSeconds int    `json:"timeout_seconds"`
		PollRequestID  string `json:"poll_request_id"`
	}{WorkerID: r.workerID, TaskQueue: r.taskQueue, TimeoutSeconds: r.pollTimeoutSeconds(), PollRequestID: r.queryPollRequest.current()}
	var response struct {
		Task   *queryClaim `json:"task"`
		Status string      `json:"poll_status"`
	}
	pollStart := time.Now()
	err = r.pollTransport().Request(pollContext, "poll query", http.MethodPost, queryTaskPath+"/poll", protocolHeader, workflowTurnsProtocol, request, &response)
	r.queryPollRequest.answered(err)
	r.recordPoll(pollContext, "query", pollStart, response.Task != nil, err)
	if err != nil {
		return false, err
	}
	task := response.Task
	if task == nil {
		if response.Status == "stale_worker_registration" {
			// Servers before 3.76.0 say this at once and also of a worker that they
			// don't know. The other polls or a heartbeat find out what is the case.
			select {
			case <-time.After(staleQueryPollDelay):
			case <-pollContext.Done():
			}
		}
		return false, nil
	}
	r.queryBusy.Store(true)
	defer func() { r.queryBusy.Store(r.queryRetired) }()
	if claimed != nil {
		claimed.query = task
	}
	if task.ID == "" || task.Run == "" || task.Attempt < 1 || task.LeaseOwner != r.workerID || task.Deadline.IsZero() || task.Lease.IsZero() {
		return true, &transport.Error{Operation: "poll query", Endpoint: r.http.Endpoint(), Code: "invalid_query_claim"}
	}
	if task.Protected != nil && (!r.protectedQueries || r.payloadCodec.Protector == nil ||
		task.Namespace != r.namespace || task.Queue != r.taskQueue) {
		return true, r.http.WrapError("poll protected query", "invalid_protected_query_claim", nil)
	}
	if err := pollContext.Err(); err != nil {
		return true, err
	}
	deadline := task.Deadline
	if task.Lease.Before(deadline) {
		deadline = task.Lease
	}
	ctx, cancel := context.WithDeadline(taskParent, deadline)
	defer cancel()
	if r.metrics != nil && ctx.Err() == nil {
		taskStart := time.Now()
		defer func() { r.recordTask(ctx, "query", taskStart, "completed", err) }()
	}
	frame, fault, abandoned := r.executeQuery(ctx, task)
	if abandoned {
		r.queryRetired = true
		identity := (&claimedTask{query: task}).attrs()
		r.logger.WarnContext(taskParent, "Retired Go query execution slot", append(identity, "retired_query_slots", 1)...)
	}
	if err := ctx.Err(); err != nil {
		if fault != nil {
			return true, errors.Join(fault, err)
		}
		return true, err
	}
	return true, r.reportQuery(ctx, task, frame, fault)
}

func (r *Registration) executeQuery(ctx context.Context, task *queryClaim) ([]byte, *queryFailure, bool) {
	handler, found := r.queries[task.Workflow][task.Name]
	if !found {
		return nil, newQueryFailure("rejected_unknown_query", "Go query is not registered", nil), false
	}
	workflowHandler, err := r.observedWorkflow(&task.workflowObservation)
	if err != nil {
		return nil, queryReplayFailure(err, r.payloadCodec.Protector != nil), false
	}
	var queryArgs []byte
	if task.Protected != nil {
		var failure *queryFailure
		queryArgs, failure = r.bindProtectedQuery(ctx, task, handler)
		if failure != nil {
			return nil, failure, false
		}
	} else {
		reader := r.payloadReader()
		reader.codec = payload.Codec{DecodeOptions: reader.codec.DecodeOptions}
		// A query is not recorded in history, so accepting an empty
		// list for a dw.Unit input cannot change a replay decision.
		queryArgs, err = reader.handlerArgument(ctx, payload.QueryInput, task.Codec, task.QueryArguments, handler.unitInput)
		if err != nil {
			return nil, queryInputFailure(err), false
		}
	}
	view, err, abandoned := r.replayObservation(ctx, &task.workflowObservation, workflowHandler)
	if err != nil {
		return nil, queryReplayFailure(err, r.payloadCodec.Protector != nil), abandoned
	}
	type result struct {
		frame []byte
		fault *queryFailure
	}
	done := make(chan result, 1)
	go func() {
		answer := result{fault: newQueryFailure("query_rejected", "Go query handler ended without returning", nil)}
		defer func() {
			if recover() != nil {
				answer = result{fault: newQueryFailure("query_rejected", "Go query handler panicked", nil)}
			}
			done <- answer
		}()
		frame, err := handler.call(view, queryArgs)
		answer = result{frame: frame, fault: queryCallbackFailure(err, r.payloadCodec.Protector != nil)}
	}()
	select {
	case answer := <-done:
		return answer.frame, answer.fault, false
	case <-ctx.Done():
		return nil, newQueryFailure("query_rejected", "Go query did not finish before its deadline", ctx.Err()), true
	}
}

// queryReplayFailure tells the caller what the worker's log says when the
// workflow's code no longer fits the history.
func queryReplayFailure(err error, protected bool) *queryFailure {
	message := "Go query could not replay workflow history"
	var shape *ShapeMismatch
	if errors.As(err, &shape) && !protected {
		message += ": " + failureText(err)
	}
	return newQueryFailure("query_rejected", message, err)
}

func queryInputFailure(err error) *queryFailure {
	return newQueryFailure("query_payload_decode_failed", "Go query arguments could not be decoded", err)
}

func queryCallbackFailure(err error, protected bool) *queryFailure {
	if err == nil {
		return nil
	}
	var input *handlerInputError
	var output *handlerOutputError
	switch {
	case errors.As(err, &input):
		return queryInputFailure(err)
	case errors.As(err, &output):
		return newQueryFailure("query_rejected", "Go query result could not be encoded", err)
	case protected:
		return newQueryFailure("query_rejected", "Go query handler failed", err)
	}
	message := boundedHandlerText(err.Error(), 4096)
	if message == "" {
		return newQueryFailure("query_rejected", "Go query handler failed", err)
	}
	return newQueryFailure("query_rejected", message, err)
}

type queryReport struct {
	queryFence
	Result  *avroEnvelope `json:"result_envelope,omitempty"`
	Failure *queryFailure `json:"failure,omitempty"`
}

func (r *Registration) reportQuery(ctx context.Context, task *queryClaim, result []byte, fault *queryFailure) error {
	var unsupported *unsupportedStagedPatch
	if fault != nil && errors.As(fault, &unsupported) {
		request := struct {
			queryFence
			RegistrationToken string `json:"registration_token"`
			Failure           struct {
				queryFailure
				ChangeID        string `json:"change_id"`
				RecordedVersion int    `json:"recorded_version"`
			} `json:"failure"`
		}{queryFence: task.queryFence, RegistrationToken: r.token}
		request.Failure.queryFailure = queryFailure{
			Type: "worker_incompatibility", Message: "Worker lacks support for this patch.", Reason: unsupportedStagedPatchReason,
		}
		request.Failure.ChangeID = unsupported.changeID
		request.Failure.RecordedVersion = unsupported.version
		return r.sendQueryReport(ctx, task, "fail", "released", request)
	}
	request := queryReport{queryFence: task.queryFence}
	if fault == nil {
		err := r.completeQuery(ctx, task, request, result)
		var refusal *transport.Error
		if !errors.Is(err, errQueryResultTooLarge) &&
			(!errors.As(err, &refusal) || refusal.StatusCode != http.StatusRequestEntityTooLarge) {
			return err
		}
		fault = newQueryFailure("query_result_exceeds_budget", "Go query result exceeds the Server limit", err)
	}
	request.Failure = fault
	return errors.Join(fault, r.sendQueryReport(ctx, task, "fail", "failed", request))
}

func (r *Registration) completeQuery(ctx context.Context, task *queryClaim, request queryReport, result []byte) error {
	limit := r.payloadLimits.payload()
	protected := r.payloadCodec.Protector != nil
	if !protected && base64.StdEncoding.EncodedLen(len(result)) > limit {
		return errQueryResultTooLarge
	}
	request.Result = &avroEnvelope{Codec: "avro", Blob: base64.StdEncoding.EncodeToString(result)}
	if protected {
		envelope, err := r.commitPayload(payload.QueryResult, request.Result)
		var oversized *workflowPayloadTooLarge
		if errors.As(err, &oversized) {
			return errQueryResultTooLarge
		}
		if err != nil {
			return err
		}
		request.Result = envelope
	}
	body, err := json.Marshal(request)
	if err != nil {
		return err
	}
	if len(body) > limit {
		return errQueryResultTooLarge
	}
	return r.sendQueryReport(ctx, task, "complete", "completed", json.RawMessage(body))
}

func (r *Registration) sendQueryReport(ctx context.Context, task *queryClaim, action, outcome string, request any) error {
	const operation = "report query"
	path := queryTaskPath + "/" + url.PathEscape(task.ID) + "/" + action
	var receipt queryReportReceipt
	send := func() error {
		receipt = queryReportReceipt{}
		return r.http.Request(ctx, operation, http.MethodPost, path, protocolHeader, workflowTurnsProtocol, request, &receipt)
	}
	err := send()
	retried := task.Protected != nil && r.protectedQueries && (outcome == "completed" || outcome == "failed") &&
		retryTerminalReport(ctx, err)
	if retried {
		// Native compares the report with its retained terminal decision,
		// including the sealed result or the failure fields.
		err = send()
	}
	if err != nil {
		return err
	}
	if receipt.Task != task.ID || receipt.Attempt != task.Attempt || receipt.Outcome != outcome ||
		receipt.Recorded == nil || (!*receipt.Recorded && !retried) {
		return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_query_receipt"}
	}
	return nil
}

type queryReportReceipt struct {
	Task     string `json:"query_task_id"`
	Attempt  int    `json:"query_task_attempt"`
	Outcome  string `json:"outcome"`
	Recorded *bool  `json:"recorded"`
}
