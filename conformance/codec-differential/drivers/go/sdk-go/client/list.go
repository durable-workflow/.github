package client

import (
	"context"
	"encoding/json"
	"errors"
	"iter"
	"net/http"
	"net/url"
	"strconv"
	"time"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
)

// StatusBucket groups run statuses the way the workflow list filters and
// reports them. A newer Server may report a bucket that this release
// doesn't name.
type StatusBucket string

// Status buckets. Running holds pending, running and waiting runs.
// Completed holds completed runs. Failed holds failed, cancelled and
// terminated runs.
const (
	StatusBucketRunning   StatusBucket = "running"
	StatusBucketCompleted StatusBucket = "completed"
	StatusBucketFailed    StatusBucket = "failed"
)

// The largest pages the Server accepts.
const (
	maxListPageSize    = 200
	maxRunListPageSize = 1024
)

// ListOptions filters and pages ListWorkflows and Workflows. The zero value
// lists every run in the client's namespace, newest first, 50 to a page.
type ListOptions struct {
	// WorkflowType keeps the runs of this workflow wire name. Empty keeps
	// every type.
	WorkflowType string
	// Status keeps the runs in this status bucket. Empty keeps every status.
	Status StatusBucket
	// Query is a visibility query, such as WorkflowType = "orders.approval"
	// AND ExecutionStatus = "Running", or a plain term that the Server
	// matches against workflow IDs and business keys. Empty applies no
	// query.
	Query string
	// PageSize is the most runs a page holds, from 1 to 200.
	// Zero uses the Server's default of 50.
	PageSize int
	// NextPageToken continues a listing from WorkflowPage.NextPageToken,
	// with the same filters. Empty reads the first page.
	NextPageToken string
}

// WorkflowSummary is the Server's list entry for one workflow run. Bind it
// to a handle with SelectRun(c, summary.WorkflowID, summary.RunID).
type WorkflowSummary struct {
	// WorkflowID is the external workflow instance ID.
	WorkflowID string
	// RunID identifies the listed run.
	RunID string
	// WorkflowType is the workflow's wire name.
	WorkflowType string
	// BusinessKey is the run's business key. It is empty when none was set.
	BusinessKey string
	// TaskQueue is the queue that serves the run.
	TaskQueue string
	// Status is the run status, such as running, waiting, completed or failed.
	Status durableworkflow.RunStatus
	// StatusBucket is the list bucket that holds Status.
	StatusBucket StatusBucket
	// Closed reports whether the run has reached a terminal status.
	Closed bool
	// BuildID is the worker build the run is pinned to. It is empty for an
	// unpinned run.
	BuildID string
	// StartedAt is when the run started. It is zero when the Server
	// reported no start time.
	StartedAt time.Time
	// ClosedAt is when the run closed. It is zero while the run is open.
	ClosedAt time.Time
}

// WorkflowPage is one page of a workflow list.
type WorkflowPage struct {
	// Workflows holds the page's runs in the Server's order.
	Workflows []WorkflowSummary
	// NextPageToken continues the listing in ListOptions.NextPageToken. It
	// is empty on the last page.
	NextPageToken string
}

type summaryResponse struct {
	WorkflowID    string  `json:"workflow_id"`
	RunID         string  `json:"run_id"`
	WorkflowType  string  `json:"workflow_type"`
	BusinessKey   *string `json:"business_key"`
	TaskQueue     *string `json:"task_queue"`
	Status        string  `json:"status"`
	StatusBucket  string  `json:"status_bucket"`
	IsTerminal    *bool   `json:"is_terminal"`
	Compatibility *string `json:"compatibility"`
	StartedAt     *string `json:"started_at"`
	ClosedAt      *string `json:"closed_at"`
}

// summary checks one entry and converts it. A known status must sit in its
// bucket, and the terminal flag must match the bucket.
func (r summaryResponse) summary() (WorkflowSummary, bool) {
	bucket := StatusBucket(r.StatusBucket)
	if r.WorkflowID == "" || r.RunID == "" || r.WorkflowType == "" || r.Status == "" || r.IsTerminal == nil {
		return WorkflowSummary{}, false
	}
	status := durableworkflow.RunStatus(r.Status)
	if want, known := statusBuckets[status]; known && bucket != want {
		return WorkflowSummary{}, false
	}
	if !knownBucket(bucket) || *r.IsTerminal != (bucket != StatusBucketRunning) {
		return WorkflowSummary{}, false
	}
	startedAt, ok := listTime(r.StartedAt)
	if !ok {
		return WorkflowSummary{}, false
	}
	closedAt, ok := listTime(r.ClosedAt)
	if !ok {
		return WorkflowSummary{}, false
	}
	return WorkflowSummary{
		WorkflowID:   r.WorkflowID,
		RunID:        r.RunID,
		WorkflowType: r.WorkflowType,
		BusinessKey:  optional(r.BusinessKey),
		TaskQueue:    optional(r.TaskQueue),
		Status:       status,
		StatusBucket: bucket,
		Closed:       *r.IsTerminal,
		BuildID:      optional(r.Compatibility),
		StartedAt:    startedAt,
		ClosedAt:     closedAt,
	}, true
}

var statusBuckets = map[durableworkflow.RunStatus]StatusBucket{
	durableworkflow.RunStatusPending:    StatusBucketRunning,
	durableworkflow.RunStatusRunning:    StatusBucketRunning,
	durableworkflow.RunStatusWaiting:    StatusBucketRunning,
	durableworkflow.RunStatusCompleted:  StatusBucketCompleted,
	durableworkflow.RunStatusFailed:     StatusBucketFailed,
	durableworkflow.RunStatusCancelled:  StatusBucketFailed,
	durableworkflow.RunStatusTerminated: StatusBucketFailed,
}

func knownBucket(bucket StatusBucket) bool {
	return bucket == StatusBucketRunning || bucket == StatusBucketCompleted || bucket == StatusBucketFailed
}

func optional(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}

func listTime(value *string) (time.Time, bool) {
	if value == nil {
		return time.Time{}, true
	}
	parsed, err := time.Parse(time.RFC3339Nano, *value)
	return parsed, err == nil
}

// pageToken reads a required next_page_token: null or a string, where an
// empty string also ends the listing.
func pageToken(raw json.RawMessage) (string, bool) {
	if len(raw) == 0 {
		return "", false
	}
	var token *string
	if json.Unmarshal(raw, &token) != nil {
		return "", false
	}
	return optional(token), true
}

// ListWorkflows reads one page of the runs in the client's namespace, newest
// first, with one request. Each run is an entry, so a workflow that
// continued as new appears once per run. Pass the page's NextPageToken in
// ListOptions.NextPageToken, with the same filters, to read the next page,
// or use Workflows to follow every page. A listing isn't a snapshot: runs
// that start or close between pages can move between them.
//
// Options are checked before any request. The Server refuses a malformed
// visibility query with an *Error whose Code is "validation_failed" and
// StatusCode 422. A response whose entries, count or page token don't hold
// together returns an *Error with Code "invalid_workflow_list".
func (c *Client) ListWorkflows(ctx context.Context, options ListOptions) (WorkflowPage, error) {
	const operation = "list workflows"
	if c == nil || c.http == nil {
		return WorkflowPage{}, errors.New("list workflows requires a configured client")
	}
	query := url.Values{}
	if options.WorkflowType != "" {
		workflowType := names.TrimWire(options.WorkflowType)
		if !names.Valid(workflowType) {
			return WorkflowPage{}, errors.New("workflow type filter must be a UTF-8 wire name of 1 to 255 bytes")
		}
		query.Set("workflow_type", workflowType)
	}
	if options.Status != "" {
		if !knownBucket(options.Status) {
			return WorkflowPage{}, errors.New("status filter must be running, completed or failed")
		}
		query.Set("status", string(options.Status))
	}
	if options.Query != "" {
		if !utf8.ValidString(options.Query) {
			return WorkflowPage{}, errors.New("visibility query must be valid UTF-8")
		}
		query.Set("query", options.Query)
	}
	if err := setPaging(query, options.PageSize, maxListPageSize, options.NextPageToken); err != nil {
		return WorkflowPage{}, err
	}
	path := "/api/workflows"
	if encoded := query.Encode(); encoded != "" {
		path += "?" + encoded
	}
	var response struct {
		Workflows     *[]summaryResponse `json:"workflows"`
		WorkflowCount *int               `json:"workflow_count"`
		NextPageToken json.RawMessage    `json:"next_page_token"`
	}
	if err := c.request(ctx, operation, http.MethodGet, path, nil, &response); err != nil {
		return WorkflowPage{}, err
	}
	invalid := &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_workflow_list"}
	token, ok := pageToken(response.NextPageToken)
	if !ok || response.Workflows == nil || response.WorkflowCount == nil || *response.WorkflowCount != len(*response.Workflows) ||
		(options.PageSize > 0 && len(*response.Workflows) > options.PageSize) {
		return WorkflowPage{}, invalid
	}
	page := WorkflowPage{Workflows: make([]WorkflowSummary, 0, len(*response.Workflows)), NextPageToken: token}
	for _, entry := range *response.Workflows {
		summary, ok := entry.summary()
		if !ok || (options.Status != "" && summary.StatusBucket != options.Status) {
			return WorkflowPage{}, invalid
		}
		page.Workflows = append(page.Workflows, summary)
	}
	return page, nil
}

// Workflows lists every run that options select, reading one page at a
// time with ListWorkflows and following each NextPageToken. It starts at
// options.NextPageToken when one is set. Each step yields one summary and a
// nil error. A failed page yields a zero summary and the error, then the
// sequence ends; runs from earlier pages have already been yielded. A page
// token the Server repeats yields an *Error with Code
// "repeated_page_token". Breaking out of the loop stops further requests.
// The sequence can be ranged over more than once; each pass starts again.
func (c *Client) Workflows(ctx context.Context, options ListOptions) iter.Seq2[WorkflowSummary, error] {
	return follow(c, "list workflows", options.NextPageToken, func(token string) ([]WorkflowSummary, string, error) {
		options.NextPageToken = token
		page, err := c.ListWorkflows(ctx, options)
		return page.Workflows, page.NextPageToken, err
	})
}

// RunListOptions pages ListRuns and Runs. The zero value lists a workflow's
// runs oldest first, up to 1024 on one page.
type RunListOptions struct {
	// NewestFirst lists the newest run first instead of the oldest. A page
	// token continues only the order that issued it.
	NewestFirst bool
	// PageSize is the most runs a page holds, from 1 to 1024. Zero uses
	// the Server's default, which is the largest page.
	PageSize int
	// NextPageToken continues a listing from RunPage.NextPageToken, with
	// the same order. Empty reads the first page.
	NextPageToken string
}

// RunSummary is the Server's entry for one run of a workflow. Bind it to a
// handle with SelectRun(c, summary.WorkflowID, summary.RunID).
type RunSummary struct {
	WorkflowSummary
	// RunNumber counts the workflow's runs from 1, in the order they
	// started. Continue-as-new starts the next number.
	RunNumber int
	// CurrentRun reports whether this is the workflow's current run.
	CurrentRun bool
}

// RunPage is one page of a workflow's runs.
type RunPage struct {
	// Runs holds the page's runs in run-number order.
	Runs []RunSummary
	// NextPageToken continues the listing in RunListOptions.NextPageToken.
	// It is empty on the last page.
	NextPageToken string
}

// ListRuns reads one page of the runs of workflowID, including runs that
// continued as new, with one request. Pass the page's NextPageToken in
// RunListOptions.NextPageToken, with the same order, to read the next page,
// or use Runs to follow every page.
//
// An invalid workflow ID returns an *Error with Code
// "invalid_execution_identity" without a request, and an unknown workflow
// an *Error with Code "instance_not_found" and StatusCode 404. A response
// for another workflow, or whose entries, count or page token don't hold
// together, returns an *Error with Code "invalid_run_list".
func (c *Client) ListRuns(ctx context.Context, workflowID string, options RunListOptions) (RunPage, error) {
	const operation = "list workflow runs"
	if c == nil || c.http == nil {
		return RunPage{}, errors.New("list workflow runs requires a configured client")
	}
	if !workflowIDPattern.MatchString(workflowID) {
		return RunPage{}, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	query := url.Values{}
	if options.NewestFirst {
		query.Set("order", "desc")
	}
	if err := setPaging(query, options.PageSize, maxRunListPageSize, options.NextPageToken); err != nil {
		return RunPage{}, err
	}
	path := "/api/workflows/" + url.PathEscape(workflowID) + "/runs"
	if encoded := query.Encode(); encoded != "" {
		path += "?" + encoded
	}
	var response struct {
		WorkflowID    string          `json:"workflow_id"`
		RunCount      *int            `json:"run_count"`
		NextPageToken json.RawMessage `json:"next_page_token"`
		Runs          *[]struct {
			summaryResponse
			RunNumber    int   `json:"run_number"`
			IsCurrentRun *bool `json:"is_current_run"`
		} `json:"runs"`
	}
	if err := c.request(ctx, operation, http.MethodGet, path, nil, &response); err != nil {
		return RunPage{}, err
	}
	invalid := &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_run_list"}
	token, ok := pageToken(response.NextPageToken)
	if !ok || response.WorkflowID != workflowID || response.Runs == nil || response.RunCount == nil ||
		*response.RunCount != len(*response.Runs) || (options.PageSize > 0 && len(*response.Runs) > options.PageSize) {
		return RunPage{}, invalid
	}
	page := RunPage{Runs: make([]RunSummary, 0, len(*response.Runs)), NextPageToken: token}
	previous := 0
	for _, entry := range *response.Runs {
		// The runs endpoint names the workflow once, not on each entry.
		entry.WorkflowID = workflowID
		summary, ok := entry.summary()
		if !ok || entry.RunNumber < 1 || entry.IsCurrentRun == nil {
			return RunPage{}, invalid
		}
		if previous != 0 && (options.NewestFirst && entry.RunNumber >= previous || !options.NewestFirst && entry.RunNumber <= previous) {
			return RunPage{}, invalid
		}
		previous = entry.RunNumber
		page.Runs = append(page.Runs, RunSummary{WorkflowSummary: summary, RunNumber: entry.RunNumber, CurrentRun: *entry.IsCurrentRun})
	}
	return page, nil
}

// Runs lists every run of workflowID, reading one page at a time with
// ListRuns and following each NextPageToken. It starts at
// options.NextPageToken when one is set. Each step yields one run and a nil
// error. A failed page yields a zero summary and the error, then the
// sequence ends. A page token the Server repeats yields an *Error with Code
// "repeated_page_token". Breaking out of the loop stops further requests.
func (c *Client) Runs(ctx context.Context, workflowID string, options RunListOptions) iter.Seq2[RunSummary, error] {
	return follow(c, "list workflow runs", options.NextPageToken, func(token string) ([]RunSummary, string, error) {
		options.NextPageToken = token
		page, err := c.ListRuns(ctx, workflowID, options)
		return page.Runs, page.NextPageToken, err
	})
}

func setPaging(query url.Values, size, largest int, token string) error {
	if size < 0 || size > largest {
		return errors.New("page size must be from 1 to " + strconv.Itoa(largest) + ", or zero for the Server's default")
	}
	if size > 0 {
		query.Set("page_size", strconv.Itoa(size))
	}
	if token != "" {
		if !utf8.ValidString(token) {
			return errors.New("page token must be a token the Server returned")
		}
		query.Set("next_page_token", token)
	}
	return nil
}

// follow yields the items of each page that fetch reads, starting at token
// and stopping after the last page, the first error, or a repeated token.
// Brent's cycle check keeps one earlier token rather than every token seen.
func follow[T any](c *Client, operation, token string, fetch func(token string) ([]T, string, error)) iter.Seq2[T, error] {
	return func(yield func(T, error) bool) {
		var zero T
		current, checkpoint := token, token
		distance, power := 0, 1
		for {
			items, next, err := fetch(current)
			if err != nil {
				yield(zero, err)
				return
			}
			if next != "" && (next == current || next == checkpoint) {
				yield(zero, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "repeated_page_token"})
				return
			}
			for _, item := range items {
				if !yield(item, nil) {
					return
				}
			}
			if next == "" {
				return
			}
			current = next
			if distance++; distance == power {
				checkpoint, distance, power = next, 0, power*2
			}
		}
	}
}
