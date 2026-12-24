package workflow

import (
	"errors"
	"slices"
	"time"

	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// Default and maximum worker session settings, as the Server applies them.
const (
	DefaultWorkerSessionLease = 120 * time.Second
	DefaultWorkerSessionTTL   = 30 * time.Minute
	MaxWorkerSessionLease     = 24 * time.Hour
	MaxWorkerSessionTTL       = 30 * 24 * time.Hour
)

const maxWorkerSessionActivities = 1000

// WorkerSessionOptions routes activities to one worker (sdk-go#294). Set it
// as ActivityOptions.WorkerSession on each activity that must run there.
//
// Activities with the same ID run on the worker that holds the session.
// The first one the Server admits creates the session for the worker that
// polls it, and that worker keeps it, renewing its lease, until the session
// is closed or its TTL passes. Use worker sessions when activities share
// something one process holds, such as files on its disk or a model in its
// GPU memory. The workflow and activity workers must set
// worker.Config.WorkerSessions.
//
// A session never makes that state durable. When the holder stops renewing
// the lease (it crashed, or lost its registration), the session expires or
// is orphaned, and another worker that polls its next activity takes it
// over and must rebuild the state. NoReacquire refuses that takeover
// instead. A closed session, or one past its TTL, can't be used again:
// later activities in it are never started. They wait until their
// schedule-to-start or schedule-to-close timeout ends them with an
// *durableworkflow.ActivityError, so give session activities one of those
// timeouts. Give each run its own session ID, for example one derived
// from the workflow ID.
//
// An activity in the session closes it for good with worker.CloseWorkerSession.
// A worker that stops leaves its sessions to the next worker that takes one of
// their activities, as if it had been lost.
type WorkerSessionOptions struct {
	// ID names the session in its namespace: 1 to 255 bytes of UTF-8.
	ID string
	// TaskQueue is the queue of the workers that can hold the session.
	// Empty uses the activity's queue. When both are set they must match.
	TaskQueue string
	// Requirements are the capabilities a worker needs to hold the session,
	// such as "gpu:l4". A worker lists them in
	// worker.Config.SessionCapabilities.
	Requirements []string
	// LeaseDuration is how long the session outlives its holder's last
	// renewal. Zero uses DefaultWorkerSessionLease. A longer lease delays
	// the takeover after the holder is lost.
	LeaseDuration time.Duration
	// TTL is the session's whole lifetime, from its creation. Renewals and
	// takeovers never extend it. Zero uses DefaultWorkerSessionTTL.
	TTL time.Duration
	// MaxConcurrentActivities is the most activities that run in the
	// session at once. Zero uses one.
	MaxConcurrentActivities int
	// MustExist runs activities only in a session that already exists:
	// the Server never creates this one.
	MustExist bool
	// NoReacquire stops any worker from taking over the session after its
	// holder is lost. Its later activities are never started.
	NoReacquire bool
}

func (options WorkerSessionOptions) prepare(activityQueue string) (*workflowcontext.WorkerSession, error) {
	id := names.TrimWire(options.ID)
	if !names.Valid(id) {
		return nil, errors.New("worker session ID must be 1–255 bytes of UTF-8")
	}
	queue := names.TrimWire(options.TaskQueue)
	if options.TaskQueue != "" && !names.Valid(queue) {
		return nil, errors.New("worker session task queue must be 1–255 bytes of UTF-8")
	}
	if queue != "" && activityQueue != "" && queue != activityQueue {
		return nil, errors.New("worker session task queue must match the activity task queue")
	}
	if len(options.Requirements) > maxWorkerSessionActivities {
		return nil, errors.New("worker session requirements are limited to 1000 entries")
	}
	requirements := make([]string, 0, len(options.Requirements))
	for _, requirement := range options.Requirements {
		requirement = names.TrimWire(requirement)
		if !names.Valid(requirement) {
			return nil, errors.New("worker session requirements must be 1–255 bytes of UTF-8")
		}
		requirements = append(requirements, requirement)
	}
	slices.Sort(requirements)
	lease, err := sessionSeconds("lease", options.LeaseDuration, DefaultWorkerSessionLease, MaxWorkerSessionLease)
	if err != nil {
		return nil, err
	}
	ttl, err := sessionSeconds("TTL", options.TTL, DefaultWorkerSessionTTL, MaxWorkerSessionTTL)
	if err != nil {
		return nil, err
	}
	activities := options.MaxConcurrentActivities
	if activities < 0 || activities > maxWorkerSessionActivities {
		return nil, errors.New("worker session max concurrent activities must be between zero and 1000")
	}
	return &workflowcontext.WorkerSession{
		ID: id, Queue: queue, Requirements: slices.Compact(requirements),
		LeaseSeconds: lease, TTLSeconds: ttl, MaxConcurrentActivities: max(1, activities),
		CreateIfMissing: !options.MustExist, AllowReacquireAfterFailure: !options.NoReacquire,
	}, nil
}

func sessionSeconds(name string, duration, fallback, limit time.Duration) (int64, error) {
	if duration == 0 {
		duration = fallback
	}
	if duration < time.Second || duration > limit || duration%time.Second != 0 {
		return 0, errors.New("worker session " + name + " must be whole seconds from one second to " + limit.String())
	}
	return int64(duration / time.Second), nil
}
