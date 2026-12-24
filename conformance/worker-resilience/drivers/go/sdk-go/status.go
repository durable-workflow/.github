package durableworkflow

// RunStatus is a workflow run's lifecycle status as reported by the Server.
// Compare it with the constants below. A newer Server may report a status
// that this release doesn't name.
type RunStatus string

// Run statuses. Pending, running and waiting runs are open. The others are
// closed.
const (
	RunStatusPending    RunStatus = "pending"
	RunStatusRunning    RunStatus = "running"
	RunStatusWaiting    RunStatus = "waiting"
	RunStatusCompleted  RunStatus = "completed"
	RunStatusFailed     RunStatus = "failed"
	RunStatusCancelled  RunStatus = "cancelled"
	RunStatusTerminated RunStatus = "terminated"
)

// ClosedReason explains how a closed run ended. A run that continued as new
// has status completed and reason continued. A timed-out run has status
// failed and reason timed_out.
type ClosedReason string

// Closed reasons recorded by the Server.
const (
	ClosedReasonCompleted  ClosedReason = "completed"
	ClosedReasonContinued  ClosedReason = "continued"
	ClosedReasonFailed     ClosedReason = "failed"
	ClosedReasonTimedOut   ClosedReason = "timed_out"
	ClosedReasonCancelled  ClosedReason = "cancelled"
	ClosedReasonTerminated ClosedReason = "terminated"
	// ClosedReasonCleanupTimedOut belongs to a cancelled run whose cleanup
	// took longer than it was allowed to. Its status is cancelled.
	ClosedReasonCleanupTimedOut ClosedReason = "cleanup_timed_out"
	// ClosedReasonCleanupFailed belongs to a cancelled run whose cleanup
	// returned another error than the cancellation. Its status is cancelled.
	ClosedReasonCleanupFailed ClosedReason = "cleanup_failed"
)

// TimeoutKind names the activity deadline that expired.
type TimeoutKind string

// Activity timeout kinds recorded by the Server. TimeoutRun and
// TimeoutExecution stop a running activity when its workflow run or
// execution deadline expires.
const (
	TimeoutScheduleToStart  TimeoutKind = "schedule_to_start"
	TimeoutStartToClose     TimeoutKind = "start_to_close"
	TimeoutScheduleToClose  TimeoutKind = "schedule_to_close"
	TimeoutHeartbeat        TimeoutKind = "heartbeat"
	TimeoutDeadlineExceeded TimeoutKind = "deadline_exceeded"
	TimeoutRun              TimeoutKind = "run"
	TimeoutExecution        TimeoutKind = "execution"
)
