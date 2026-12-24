package client

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"time"
	"unicode/utf8"
)

// The largest pages the Server accepts for workers and task queues.
const maxWorkerPageSize = 100

// WorkerListOptions filters and pages ListWorkers. The zero value lists the
// workers whose heartbeats reach the Server, in the order of their IDs.
type WorkerListOptions struct {
	// TaskQueue keeps the workers of this queue. Empty keeps every queue.
	TaskQueue string
	// Status keeps the workers with this status, such as active or draining.
	// "stale" lists the ones whose heartbeats have stopped, which are left
	// out otherwise.
	Status string
	// PageSize is the most workers a page holds, from 1 to 100. Zero uses
	// the Server's default of 100.
	PageSize int
	// NextPageToken continues a listing from WorkerPage.NextPageToken, with
	// the same filters. Empty reads the first page.
	NextPageToken string
}

// WorkerDescription is the Server's entry for one registered worker.
type WorkerDescription struct {
	// WorkerID is the ID that the worker registered with.
	WorkerID string
	// TaskQueue is the queue it polls.
	TaskQueue string
	// Runtime is the language of its SDK, such as go, and SDKVersion the
	// SDK's version. SDKVersion is empty when the worker didn't report it.
	Runtime    string
	SDKVersion string
	// BuildID is empty for a worker without one.
	BuildID string
	// Status is active, draining or, when its heartbeats have stopped, stale.
	Status string
	// WorkflowTypes and ActivityTypes are what it can run.
	WorkflowTypes []string
	ActivityTypes []string
	// LastHeartbeatAt is zero when the Server has had no heartbeat.
	LastHeartbeatAt time.Time
	RegisteredAt    time.Time
}

// WorkerPage is one page of registered workers.
type WorkerPage struct {
	Workers []WorkerDescription
	// NextPageToken continues the listing in WorkerListOptions.NextPageToken.
	// It is empty on the last page.
	NextPageToken string
}

// TaskCounts is how many tasks of one kind a queue holds.
type TaskCounts struct {
	// Ready tasks wait for a worker.
	Ready int
	// Leased tasks are with one.
	Leased int
}

// TaskQueueDescription is what waits in one task queue, and for whom.
type TaskQueueDescription struct {
	Name          string
	WorkflowTasks TaskCounts
	ActivityTasks TaskCounts
	// ActiveWorkers is how many workers with a current heartbeat poll the
	// queue. ListWorkers names them.
	ActiveWorkers int
}

// TaskQueuePage is one page of the namespace's task queues.
type TaskQueuePage struct {
	TaskQueues []TaskQueueDescription
	// NextPageToken continues the listing. It is empty on the last page.
	NextPageToken string
}

type workerResponse struct {
	WorkerID        string   `json:"worker_id"`
	TaskQueue       string   `json:"task_queue"`
	Runtime         string   `json:"runtime"`
	SDKVersion      *string  `json:"sdk_version"`
	BuildID         *string  `json:"build_id"`
	Status          string   `json:"status"`
	WorkflowTypes   []string `json:"supported_workflow_types"`
	ActivityTypes   []string `json:"supported_activity_types"`
	LastHeartbeatAt *string  `json:"last_heartbeat_at"`
	RegisteredAt    *string  `json:"registered_at"`
}

func (r workerResponse) description() (WorkerDescription, bool) {
	heartbeat, heartbeatOK := listTime(r.LastHeartbeatAt)
	registered, registeredOK := listTime(r.RegisteredAt)
	return WorkerDescription{
		WorkerID:        r.WorkerID,
		TaskQueue:       r.TaskQueue,
		Runtime:         r.Runtime,
		SDKVersion:      optional(r.SDKVersion),
		BuildID:         optional(r.BuildID),
		Status:          r.Status,
		WorkflowTypes:   r.WorkflowTypes,
		ActivityTypes:   r.ActivityTypes,
		LastHeartbeatAt: heartbeat,
		RegisteredAt:    registered,
	}, r.WorkerID != "" && r.TaskQueue != "" && r.Status != "" && heartbeatOK && registeredOK
}

type taskQueueResponse struct {
	Name  string `json:"name"`
	Stats *struct {
		WorkflowTasks taskCountsResponse `json:"workflow_tasks"`
		ActivityTasks taskCountsResponse `json:"activity_tasks"`
	} `json:"stats"`
	Admission struct {
		WorkflowTasks struct {
			ActiveWorkers int `json:"active_worker_count"`
		} `json:"workflow_tasks"`
	} `json:"admission"`
}

type taskCountsResponse struct {
	Ready  int `json:"ready_count"`
	Leased int `json:"leased_count"`
}

func (r taskQueueResponse) description() (TaskQueueDescription, bool) {
	if r.Name == "" || r.Stats == nil {
		return TaskQueueDescription{}, false
	}
	return TaskQueueDescription{
		Name:          r.Name,
		WorkflowTasks: TaskCounts(r.Stats.WorkflowTasks),
		ActivityTasks: TaskCounts(r.Stats.ActivityTasks),
		ActiveWorkers: r.Admission.WorkflowTasks.ActiveWorkers,
	}, true
}

// ListWorkers reads one page of the workers registered in the client's
// namespace with one request. Pass the page's NextPageToken in
// WorkerListOptions.NextPageToken, with the same filters, to read the next
// page.
func (c *Client) ListWorkers(ctx context.Context, options WorkerListOptions) (WorkerPage, error) {
	const operation = "list workers"
	if c == nil || c.http == nil {
		return WorkerPage{}, errors.New("list workers requires a configured client")
	}
	query := url.Values{}
	for name, value := range map[string]string{"task_queue": options.TaskQueue, "status": options.Status} {
		if !utf8.ValidString(value) {
			return WorkerPage{}, errors.New("a worker filter must be valid UTF-8")
		}
		if value != "" {
			query.Set(name, value)
		}
	}
	if err := setPaging(query, options.PageSize, maxWorkerPageSize, options.NextPageToken); err != nil {
		return WorkerPage{}, err
	}
	var response struct {
		Workers       *[]workerResponse `json:"workers"`
		NextPageToken json.RawMessage   `json:"next_page_token"`
	}
	if err := c.request(ctx, operation, http.MethodGet, withQuery("/api/workers", query), nil, &response); err != nil {
		return WorkerPage{}, err
	}
	invalid := &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_worker_list"}
	token, ok := pageToken(response.NextPageToken)
	if !ok || response.Workers == nil {
		return WorkerPage{}, invalid
	}
	page := WorkerPage{Workers: make([]WorkerDescription, 0, len(*response.Workers)), NextPageToken: token}
	for _, entry := range *response.Workers {
		worker, ok := entry.description()
		if !ok {
			return WorkerPage{}, invalid
		}
		page.Workers = append(page.Workers, worker)
	}
	return page, nil
}

// DescribeWorker reads one registered worker, also one whose heartbeats have
// stopped. An unknown ID returns an *Error with Code "worker_not_found" and
// StatusCode 404.
func (c *Client) DescribeWorker(ctx context.Context, workerID string) (WorkerDescription, error) {
	const operation = "describe worker"
	if c == nil || c.http == nil || !pathSegment(workerID) {
		return WorkerDescription{}, errors.New("describe worker requires a configured client and a worker ID")
	}
	var response workerResponse
	if err := c.request(ctx, operation, http.MethodGet, "/api/workers/"+url.PathEscape(workerID), nil, &response); err != nil {
		return WorkerDescription{}, err
	}
	worker, ok := response.description()
	if !ok || worker.WorkerID != workerID {
		return WorkerDescription{}, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_worker_response"}
	}
	return worker, nil
}

// ListTaskQueues reads one page of the namespace's task queues, in the order
// of their names, with one request. An empty nextPageToken reads the first
// page.
func (c *Client) ListTaskQueues(ctx context.Context, nextPageToken string) (TaskQueuePage, error) {
	const operation = "list task queues"
	if c == nil || c.http == nil {
		return TaskQueuePage{}, errors.New("list task queues requires a configured client")
	}
	query := url.Values{}
	if err := setPaging(query, 0, maxWorkerPageSize, nextPageToken); err != nil {
		return TaskQueuePage{}, err
	}
	var response struct {
		TaskQueues    *[]taskQueueResponse `json:"task_queues"`
		NextPageToken json.RawMessage      `json:"next_page_token"`
	}
	if err := c.request(ctx, operation, http.MethodGet, withQuery("/api/task-queues", query), nil, &response); err != nil {
		return TaskQueuePage{}, err
	}
	invalid := &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_task_queue_list"}
	token, ok := pageToken(response.NextPageToken)
	if !ok || response.TaskQueues == nil {
		return TaskQueuePage{}, invalid
	}
	page := TaskQueuePage{TaskQueues: make([]TaskQueueDescription, 0, len(*response.TaskQueues)), NextPageToken: token}
	for _, entry := range *response.TaskQueues {
		queue, ok := entry.description()
		if !ok {
			return TaskQueuePage{}, invalid
		}
		page.TaskQueues = append(page.TaskQueues, queue)
	}
	return page, nil
}

// DescribeTaskQueue reads one task queue. The Server answers for any name,
// also for a queue that nothing has used yet.
func (c *Client) DescribeTaskQueue(ctx context.Context, taskQueue string) (TaskQueueDescription, error) {
	const operation = "describe task queue"
	if c == nil || c.http == nil || !pathSegment(taskQueue) {
		return TaskQueueDescription{}, errors.New("describe task queue requires a configured client and a task queue")
	}
	var response taskQueueResponse
	if err := c.request(ctx, operation, http.MethodGet, "/api/task-queues/"+url.PathEscape(taskQueue), nil, &response); err != nil {
		return TaskQueueDescription{}, err
	}
	queue, ok := response.description()
	if !ok || queue.Name != taskQueue {
		return TaskQueueDescription{}, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_task_queue_response"}
	}
	return queue, nil
}

// pathSegment reports whether value can stand alone in a request path. HTTP
// intermediaries resolve dot segments.
func pathSegment(value string) bool {
	return value != "" && value != "." && value != ".." && utf8.ValidString(value)
}

func withQuery(path string, query url.Values) string {
	if encoded := query.Encode(); encoded != "" {
		return path + "?" + encoded
	}
	return path
}
