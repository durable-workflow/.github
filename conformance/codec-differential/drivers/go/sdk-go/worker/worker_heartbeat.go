package worker

import (
	"context"
	"errors"
	"net/http"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
)

const workerHeartbeatPath = "/api/worker/heartbeat"

type workerTaskSlots struct {
	WorkflowAvailable int  `json:"workflow_available"`
	ActivityAvailable int  `json:"activity_available"`
	QueryAvailable    *int `json:"query_available,omitempty"`
	SessionAvailable  *int `json:"session_available,omitempty"`
}

func (r *Registration) availableTaskSlots() workerTaskSlots {
	var slots workerTaskSlots
	if len(r.workflows) > 0 {
		slots.WorkflowAvailable = max(0, cap(r.workflowSlot)-int(r.workflowBusy.Load()))
	}
	if len(r.activities) > 0 {
		slots.ActivityAvailable = max(0, cap(r.activitySlot)-int(r.activityBusy.Load()))
	}
	if len(r.queries) > 0 {
		available := 0
		if !r.queryBusy.Load() {
			available = cap(r.querySlot)
		}
		slots.QueryAvailable = &available
	}
	if r.sessions != nil {
		available := r.sessions.available()
		slots.SessionAvailable = &available
	}
	return slots
}

// runWorkerHeartbeats runs until ctx ends, until the Server has superseded the
// registration, or until another process has registered the worker's ID. No
// later heartbeat would be accepted then.
func (r *Registration) runWorkerHeartbeats(ctx context.Context) error {
	timer := time.NewTimer(r.heartbeatEvery)
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-timer.C:
			requestCtx, cancel := context.WithTimeout(ctx, r.heartbeatEvery)
			err := r.reportWorkerSlots(requestCtx)
			cancel()
			if ctx.Err() != nil {
				return nil
			}
			if registrationSuperseded(err) {
				return errRegistrationSuperseded
			}
			if anotherRegistration(err) {
				inUse := &WorkerIDInUseError{WorkerID: r.workerID}
				r.logger.ErrorContext(ctx, "Go worker stops: another process has registered its worker ID", "worker_id", r.workerID,
					"task_queue", r.taskQueue, "what_to_do", "give each worker process a WorkerID of its own")
				return inUse
			}
			if serverLost(err) {
				r.link.failed(ctx, "Go worker lost the Server; it tries again until the Server answers", err)
			} else if err != nil {
				attrs := append([]any{"worker_id", r.workerID}, failureAttrs(err)...)
				r.logger.WarnContext(ctx, "Go worker heartbeat failed", attrs...)
			}
			timer.Reset(r.heartbeatEvery)
		}
	}
}

// anotherRegistration reports whether the Server refused a request because the
// worker's ID has a newer registration than the one that sent it.
func anotherRegistration(err error) bool {
	var request *transport.Error
	return errors.As(err, &request) && request.Code == "lease_credential_mismatch"
}

func (r *Registration) reportWorkerSlots(ctx context.Context) error {
	const operation = "report worker slots"
	request := struct {
		WorkerID string          `json:"worker_id"`
		Slots    workerTaskSlots `json:"task_slots"`
	}{WorkerID: r.workerID, Slots: r.availableTaskSlots()}
	var response struct {
		WorkerID     string `json:"worker_id"`
		Acknowledged bool   `json:"acknowledged"`
	}
	if err := r.http.Request(ctx, operation, http.MethodPost, workerHeartbeatPath, protocolHeader, protocolVersion, request, &response); err != nil {
		return err
	}
	if !response.Acknowledged || response.WorkerID != r.workerID {
		return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_worker_heartbeat_receipt"}
	}
	return nil
}
