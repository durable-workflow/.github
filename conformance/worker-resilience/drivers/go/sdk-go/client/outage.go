package client

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"
)

// A run goes on while the Server is away, so a client that waits for its
// result repeats a read that got no answer. All SDKs share the rule
// (.github#928).
const (
	outageLimit       = 5 * time.Minute
	firstOutageDelay  = 500 * time.Millisecond
	longestOutageWait = 5 * time.Second
	waitingReadLimit  = 30 * time.Second
)

// waitingReads repeats the reads of one waiting call through an outage.
type waitingReads struct {
	client *Client
	// waits names what the caller waits for, such as workflow "order".
	waits string
	// limit bounds one read, because a Server can also hang.
	limit    time.Duration
	answered time.Time
	delay    time.Duration
	// away is set while the Server doesn't answer.
	away bool
}

func newWaitingReads(client *Client, waits string) *waitingReads {
	return &waitingReads{client: client, waits: waits, limit: waitingReadLimit, answered: time.Now()}
}

// do calls read until the Server answers it, ctx ends or, when ctx has no
// deadline, the Server has been away for outageLimit. The last error then says
// how long the Server was away.
func (reads *waitingReads) do(ctx context.Context, read func(context.Context) error) error {
	for {
		attempt, cancel := context.WithTimeout(ctx, reads.limit)
		err := read(attempt)
		cancel()
		var failed *Error
		if err == nil || !errors.As(err, &failed) || !failed.unanswered {
			reads.answered, reads.delay, reads.away = time.Now(), 0, false
			return err
		}
		if ctx.Err() != nil {
			return reads.end(failed)
		}
		if !reads.away {
			reads.away = true
			reads.client.warnings.LogAttrs(ctx, slog.LevelWarn,
				fmt.Sprintf("%s: the Server doesn't answer, the client keeps asking: %s", reads.waits, failed))
		}
		reads.delay = max(firstOutageDelay, min(reads.delay*2, longestOutageWait))
		delay := max(reads.delay, time.Duration(failed.RetryAfterSeconds)*time.Second)
		if _, bounded := ctx.Deadline(); !bounded {
			left := outageLimit - time.Since(reads.answered)
			if left <= 0 {
				return reads.end(failed)
			}
			delay = min(delay, left)
		}
		select {
		case <-ctx.Done():
			failed.cause = ctx.Err()
			return reads.end(failed)
		case <-time.After(delay):
		}
	}
}

func (reads *waitingReads) end(failed *Error) error {
	if !reads.away {
		return failed
	}
	away := fmt.Sprintf("the Server hasn't answered for %s", time.Since(reads.answered).Round(time.Second))
	if failed.Detail != "" {
		away += ": " + failed.Detail
	}
	failed.Detail = away
	return failed
}
