package worker

import (
	"context"
	"errors"
	"fmt"
	"math/rand/v2"
	"net/http"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
)

const (
	// reportGrace is how long a report may still be sent once the worker's
	// shutdown time has run out, counted from the report's first request.
	reportGrace = 5 * time.Second
	// reportRequestBudget bounds one request, so a connection that stops
	// answering doesn't use up the whole claim.
	reportRequestBudget = 30 * time.Second
	// stoppingRequestBudget is the same bound once the worker stops, so that a
	// request without an answer is repeated within its shutdown time.
	stoppingRequestBudget = 10 * time.Second

	firstReportRetryDelay = 250 * time.Millisecond
	maxReportRetryDelay   = 4 * time.Second
	maxReportRetryAfter   = 60 * time.Second
)

// reportContext bounds the report of a claimed task's outcome. It ends with
// the claim, because the Server refuses the outcome after that. It outlives
// taskContext, which ends when the worker's shutdown time runs out, but only
// until the report has had reportGrace.
func reportContext(taskContext context.Context, leaseExpires time.Time) (context.Context, context.CancelFunc) {
	ctx, cancel := context.WithDeadline(context.WithoutCancel(taskContext), leaseExpires)
	graceEnds := time.Now().Add(reportGrace)
	stop := context.AfterFunc(taskContext, func() {
		timer := time.NewTimer(time.Until(graceEnds))
		defer timer.Stop()
		select {
		case <-timer.C:
			cancel()
		case <-ctx.Done():
		}
	})
	return ctx, func() {
		stop()
		cancel()
	}
}

// deliverReport sends a report until the Server answers it or ctx ends. It
// repeats a request that got no answer or a transient refusal, and in a
// running worker one whose token was refused, so send must
// send the same report each time and accept the answer to a repeated one.
// repeated tells send that an earlier request may have been recorded.
func (r *Registration) deliverReport(ctx context.Context, operation string, attrs []any, send func(ctx context.Context, repeated bool) error) error {
	limit := firstReportRetryDelay
	for repeated := false; ; repeated = true {
		request, cancel := r.reportRequest(ctx)
		err := send(request, repeated)
		cancel()
		if err == nil || !transientReportFailure(err) && !r.ridesOutRefusal(err) {
			return err
		}
		attrs := append([]any{"worker_id", r.workerID, "operation", operation}, attrs...)
		if !waitForReportRetry(ctx, rand.N(limit), err) {
			if r.logger != nil {
				r.logger.ErrorContext(ctx, "Go worker gave up on a task report; the Server may not have the outcome",
					append(attrs, failureAttrs(err)...)...)
			}
			return &undeliveredReport{last: err}
		}
		if !repeated && r.logger != nil {
			r.logger.WarnContext(ctx, "Go worker could not deliver a task report; sending it again while the claim lasts",
				append(attrs, failureAttrs(err)...)...)
		}
		limit = min(2*limit, maxReportRetryDelay)
	}
}

// reportRequest bounds one request of a report.
func (r *Registration) reportRequest(ctx context.Context) (context.Context, context.CancelFunc) {
	request, cancel := context.WithTimeout(ctx, reportRequestBudget)
	if r.stopping == nil {
		return request, cancel
	}
	stop := context.AfterFunc(r.stopping, func() {
		timer := time.NewTimer(stoppingRequestBudget)
		defer timer.Stop()
		select {
		case <-timer.C:
			cancel()
		case <-request.Done():
		}
	})
	return request, func() {
		stop()
		cancel()
	}
}

// undeliveredReport is the last failure of a report that the Server never
// answered.
type undeliveredReport struct{ last error }

func (e *undeliveredReport) Error() string { return e.last.Error() }
func (e *undeliveredReport) Unwrap() error { return e.last }

// lostOutcomes collects what a stopping worker could not report.
type lostOutcomes struct {
	mu   sync.Mutex
	errs []error
}

// add keeps the outcome of a finished activity whose report failed with err.
// The kept error doesn't wrap err, which can be a cancelled context: Run's
// caller must not take a lost outcome for an ordinary stop.
func (l *lostOutcomes) add(claim *activityClaim, err error) {
	var undelivered *undeliveredReport
	if claim == nil || !errors.As(err, &undelivered) {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	l.errs = append(l.errs, fmt.Errorf("the worker stopped before the Server took the outcome of activity %s "+
		"(workflow %s, attempt %d, task %s). The activity has finished, and it runs again if its retry policy allows it. "+
		"The last failure: %v",
		claim.Type, claim.WorkflowID, claim.AttemptNumber, claim.TaskID, undelivered.last))
}

func (l *lostOutcomes) err() error {
	l.mu.Lock()
	defer l.mu.Unlock()
	return errors.Join(l.errs...)
}

// waitForReportRetry waits for delay, or for the Server's retry_after when
// that is longer. It returns false when ctx ends first.
func waitForReportRetry(ctx context.Context, delay time.Duration, failed error) bool {
	var refusal *transport.Error
	if errors.As(failed, &refusal) {
		after := time.Duration(min(refusal.RetryAfterSeconds, int(maxReportRetryAfter/time.Second))) * time.Second
		delay = max(delay, after)
	}
	if deadline, ok := ctx.Deadline(); ctx.Err() != nil || (ok && delay >= time.Until(deadline)) {
		return false
	}
	timer := time.NewTimer(delay)
	defer timer.Stop()
	select {
	case <-timer.C:
		return ctx.Err() == nil
	case <-ctx.Done():
		return false
	}
}

// transientReportFailure reports whether the same request can succeed later:
// it got no complete answer, or the Server or a proxy could not serve it.
func transientReportFailure(err error) bool {
	var failed *transport.Error
	if !errors.As(err, &failed) {
		return false
	}
	switch failed.Code {
	case "request_failed":
		if failed.StatusCode == 0 {
			return true
		}
	case "response_read_failed":
		return true
	}
	if failed.StatusCode != http.StatusTooManyRequests && failed.StatusCode < http.StatusInternalServerError {
		return false
	}
	if retryable, stated := failed.Retryable(); stated {
		return retryable
	}
	switch failed.StatusCode {
	case http.StatusServiceUnavailable:
		// Native marks a storage refusal that can pass as retryable.
		return failed.Code != "storage_pressure"
	case http.StatusInternalServerError, http.StatusBadGateway, http.StatusGatewayTimeout:
		switch failed.Code {
		case "request_refused", "server_error", "storage_unavailable", "backend_unavailable":
			return true
		}
	}
	return false
}
