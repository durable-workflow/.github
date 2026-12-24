package worker

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"time"
)

// heartbeatResumeCapability is the worker capability that asks the Server
// to carry the last heartbeat of earlier attempts in each retry's claim.
const heartbeatResumeCapability = "activity_heartbeat_resume"

// ActivityHeartbeatCheckpoint is the last heartbeat with details that the
// Server recorded for an earlier attempt of the current activity.
type ActivityHeartbeatCheckpoint struct {
	// Details is the JSON object or array that the heartbeat recorded, as
	// ActivityProgress.Details sent it.
	Details json.RawMessage
	// RecordedAt is when the Server recorded the heartbeat.
	RecordedAt time.Time
}

// ErrActivityHeartbeatResumeUnavailable reports that the current attempt
// carries no heartbeat checkpoint information: the worker runs the activity
// locally, or the context isn't an activity's. It differs from an attempt with no
// checkpoint, for which LastActivityHeartbeat returns nil.
var ErrActivityHeartbeatResumeUnavailable = errors.New("activity heartbeat resume is unavailable for this attempt")

type activityHeartbeatResumeKey struct{}

type activityHeartbeatResume struct {
	checkpoint *ActivityHeartbeatCheckpoint
}

// LastActivityHeartbeat returns the last heartbeat with details that an
// earlier attempt of the current activity recorded, so a retry can resume
// from it. It returns nil on a first attempt and on a retry whose earlier
// attempts recorded no details. Pass the context from an activity callback
// or a context derived from it.
func LastActivityHeartbeat(ctx context.Context) (*ActivityHeartbeatCheckpoint, error) {
	resume, ok := ctx.Value(activityHeartbeatResumeKey{}).(*activityHeartbeatResume)
	if !ok {
		return nil, ErrActivityHeartbeatResumeUnavailable
	}
	if resume.checkpoint == nil {
		return nil, nil
	}
	checkpoint := *resume.checkpoint
	checkpoint.Details = bytes.Clone(checkpoint.Details)
	return &checkpoint, nil
}

var errInvalidHeartbeatResume = errors.New("activity claim has an inconsistent heartbeat checkpoint")

// heartbeatResume reads the claim's checkpoint. A claim without either
// field has no checkpoint information. Both fields must be present, both
// null or both set, a checkpoint only on a retry, and the claim must belong
// to this worker's namespace and task queue.
func (claim *activityClaim) heartbeatResume(namespace, taskQueue string) (*activityHeartbeatResume, error) {
	if claim.LastHeartbeatDetails == nil && claim.LastHeartbeatAt == nil {
		return nil, nil
	}
	isNull := func(raw json.RawMessage) bool { return string(bytes.TrimSpace(raw)) == "null" }
	if claim.LastHeartbeatDetails == nil || claim.LastHeartbeatAt == nil || claim.AttemptNumber < 1 ||
		claim.ExecutionID == "" || claim.WorkflowID == "" || claim.RunID == "" || claim.Type == "" ||
		!strings.EqualFold(claim.Namespace, namespace) || (claim.TaskQueue != "" && claim.TaskQueue != taskQueue) {
		return nil, errInvalidHeartbeatResume
	}
	if isNull(claim.LastHeartbeatDetails) && isNull(claim.LastHeartbeatAt) {
		return &activityHeartbeatResume{}, nil
	}
	details := bytes.TrimSpace(claim.LastHeartbeatDetails)
	var at string
	if claim.AttemptNumber < 2 || isNull(claim.LastHeartbeatDetails) || !json.Valid(details) ||
		!slices.Contains([]byte("{["), details[0]) || json.Unmarshal(claim.LastHeartbeatAt, &at) != nil {
		return nil, errInvalidHeartbeatResume
	}
	recorded, err := time.Parse(time.RFC3339Nano, at)
	if err != nil {
		return nil, errInvalidHeartbeatResume
	}
	return &activityHeartbeatResume{checkpoint: &ActivityHeartbeatCheckpoint{Details: bytes.Clone(details), RecordedAt: recorded}}, nil
}
