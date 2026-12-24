package workflowcontext

// ActivityOptions contains the wire fields authored with a remote activity.
type ActivityOptions struct {
	TaskQueue          string               `json:"queue,omitempty"`
	RetryPolicy        *ActivityRetryPolicy `json:"retry_policy,omitempty"`
	CancellationPolicy string               `json:"cancellation_policy,omitempty"`
	WorkerSession      *WorkerSession       `json:"worker_session,omitempty"`
	ActivityTimeouts
}

// WorkerSession is the worker_session field of a schedule_activity command,
// with every option explicit. Requirements are sorted and unique.
type WorkerSession struct {
	ID                         string   `json:"session_id"`
	Queue                      string   `json:"queue,omitempty"`
	Requirements               []string `json:"requirements"`
	LeaseSeconds               int64    `json:"lease_seconds"`
	TTLSeconds                 int64    `json:"ttl_seconds"`
	MaxConcurrentActivities    int      `json:"max_concurrent_activities"`
	CreateIfMissing            bool     `json:"create_if_missing"`
	AllowReacquireAfterFailure bool     `json:"allow_reacquire_after_failure"`
}

// ActivityTimeouts contains whole-second command and history deadline fields.
type ActivityTimeouts struct {
	StartToClose    int64 `json:"start_to_close_timeout,omitempty"`
	ScheduleToStart int64 `json:"schedule_to_start_timeout,omitempty"`
	ScheduleToClose int64 `json:"schedule_to_close_timeout,omitempty"`
	Heartbeat       int64 `json:"heartbeat_timeout,omitempty"`
}

// ActivityRetryPolicy contains the normalized retry settings in commands and history.
type ActivityRetryPolicy struct {
	// Zero attempts and a nil backoff leave the default to the Server.
	MaxAttempts            int      `json:"max_attempts,omitempty"`
	BackoffSeconds         []int64  `json:"backoff_seconds,omitzero"`
	NonRetryableErrorTypes []string `json:"non_retryable_error_types,omitempty"`
}
