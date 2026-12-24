package worker

import (
	"context"
	"errors"
	"log/slog"
	"math/rand/v2"
	"net/http"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
)

// serverLink writes one log line when a worker loses its Server and one when
// the Server answers again, however many pollers notice it. A nil link writes
// nothing.
type serverLink struct {
	logger *slog.Logger
	attrs  []any

	mu   sync.Mutex
	lost time.Time
}

func newServerLink(config Config) *serverLink {
	logger := config.Logger
	if logger == nil {
		logger = slog.Default()
	}
	return &serverLink{logger: logger, attrs: []any{"worker_id", config.WorkerID, "task_queue", config.TaskQueue}}
}

func (link *serverLink) failed(ctx context.Context, message string, err error) {
	if link == nil {
		return
	}
	link.mu.Lock()
	defer link.mu.Unlock()
	if !link.lost.IsZero() {
		return
	}
	link.lost = time.Now()
	link.logger.WarnContext(ctx, message, append(link.attrs[:len(link.attrs):len(link.attrs)], failureAttrs(err)...)...)
}

func (link *serverLink) answered(ctx context.Context) {
	if link == nil {
		return
	}
	link.mu.Lock()
	defer link.mu.Unlock()
	if link.lost.IsZero() {
		return
	}
	link.logger.InfoContext(ctx, "The Server answers the Go worker again",
		append(link.attrs[:len(link.attrs):len(link.attrs)], "after", time.Since(link.lost).Round(time.Millisecond))...)
	link.lost = time.Time{}
}

// serverLost reports whether err means that the Server didn't answer
// completely, or that it or a proxy in front of it can't answer now. A 4xx
// answer is certain, even if its text broke off.
func serverLost(err error) bool {
	var failed *transport.Error
	if !errors.As(err, &failed) {
		return false
	}
	switch {
	case failed.StatusCode == 0:
		return failed.Code == "request_failed"
	case failed.StatusCode >= http.StatusInternalServerError:
		return true
	case failed.StatusCode < http.StatusBadRequest:
		return failed.Code == "response_read_failed"
	}
	return false
}

// waitBeforeRetry waits after the given number of failures in a row: up to a
// quarter of a second at first, then up to twice as long each time, and at
// most 4 seconds, or as long as the Server asks.
func waitBeforeRetry(ctx context.Context, failures int, failed error) {
	delay := rand.N(min(firstReportRetryDelay<<min(max(failures, 1)-1, 6), maxReportRetryDelay))
	var refusal *transport.Error
	if errors.As(failed, &refusal) {
		after := time.Duration(min(refusal.RetryAfterSeconds, int(maxReportRetryAfter/time.Second))) * time.Second
		delay = max(delay, after)
	}
	select {
	case <-time.After(delay):
	case <-ctx.Done():
	}
}
