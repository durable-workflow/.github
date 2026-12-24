package worker

import (
	"encoding/json"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

type activitySchedule struct {
	Arguments          json.RawMessage `json:"arguments"`
	Queue              string          `json:"queue"`
	CancellationPolicy string          `json:"cancellation_policy"`
	// WorkerSession is the session routing Native records for a session
	// activity (server#1655). It is absent for other activities.
	WorkerSession json.RawMessage `json:"worker_session"`
	Policy        struct {
		workflowcontext.ActivityRetryPolicy
		workflowcontext.ActivityTimeouts
	} `json:"retry_policy"`
}

func validActivityTimeout(kind string) bool {
	switch kind {
	case "schedule_to_start", "start_to_close", "schedule_to_close", "heartbeat", "deadline_exceeded":
		return true
	default:
		return false
	}
}
