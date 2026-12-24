package workflow

import "time"

// CancellationError reports a cooperative cancellation delivered at a durable
// workflow operation. A handler can inspect it with errors.As and perform its
// cleanup before returning.
type CancellationError struct {
	// ScopeID names the cancellation scope whose cancellation was delivered.
	// It is empty when the run itself was cancelled.
	ScopeID         string
	RequestID       string
	Reason          string
	RequestedAt     time.Time
	CleanupDeadline time.Time
	// Cause says why the cancellation was requested. It is
	// CancellationTimeout when the run's work deadline passed and the Server
	// asked for timeout cleanup; the run then closes timed out once the
	// workflow returns, whatever it returns.
	Cause CancellationCause
}

// CancellationCause says why a cooperative cancellation was requested.
type CancellationCause string

const (
	// CancellationRequested is a cancellation that a client, a parent
	// workflow or a cancellation scope requested.
	CancellationRequested CancellationCause = "cancellation"
	// CancellationTimeout is timeout cleanup: the run started with
	// client.StartOptions.TimeoutCleanup and its work deadline passed. The
	// workflow has until CleanupDeadline, the hard timeout, to clean up.
	CancellationTimeout CancellationCause = "timeout"
)

func (err *CancellationError) Error() string {
	if err.ScopeID != "" {
		return "cancellation scope cancellation requested"
	}
	return "workflow cancellation requested"
}
