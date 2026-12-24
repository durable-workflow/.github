package client

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"reflect"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/payload"
)

// ScheduleOverlapPolicy decides what a schedule does when it fires while
// the run it started last is still open.
type ScheduleOverlapPolicy string

// Overlap policies. The Server uses ScheduleOverlapSkip when none is given.
const (
	// ScheduleOverlapSkip skips the fire.
	ScheduleOverlapSkip ScheduleOverlapPolicy = "skip"
	// ScheduleOverlapBufferOne starts one buffered run after the open run
	// closes and skips further fires meanwhile.
	ScheduleOverlapBufferOne ScheduleOverlapPolicy = "buffer_one"
	// ScheduleOverlapBufferAll buffers every fire and starts them in order.
	ScheduleOverlapBufferAll ScheduleOverlapPolicy = "buffer_all"
	// ScheduleOverlapCancelOther requests cancellation of the open run and
	// starts a new one.
	ScheduleOverlapCancelOther ScheduleOverlapPolicy = "cancel_other"
	// ScheduleOverlapTerminateOther terminates the open run and starts a new
	// one.
	ScheduleOverlapTerminateOther ScheduleOverlapPolicy = "terminate_other"
	// ScheduleOverlapAllowAll starts a new run alongside the open one.
	ScheduleOverlapAllowAll ScheduleOverlapPolicy = "allow_all"
)

// ScheduleStatus is a schedule's state. A newer Server may report a status
// that this release doesn't name.
type ScheduleStatus string

// Schedule statuses that ListSchedules can filter on.
const (
	ScheduleStatusActive ScheduleStatus = "active"
	ScheduleStatusPaused ScheduleStatus = "paused"
)

// ScheduleSpec says when a schedule fires. A schedule fires at the earliest
// next time of any cron expression or interval.
type ScheduleSpec struct {
	// CronExpressions are five-field cron expressions, such as "0 3 * * *",
	// evaluated in Timezone.
	CronExpressions []string
	// Intervals fire at fixed periods counted from the Unix epoch.
	Intervals []ScheduleInterval
	// Timezone is an IANA zone name for the cron expressions, such as
	// "Europe/Budapest". Empty uses UTC.
	Timezone string
}

// ScheduleInterval fires every Every, shifted by Offset. Both are whole
// seconds; the Server stores them as ISO 8601 durations.
type ScheduleInterval struct {
	Every  time.Duration
	Offset time.Duration
}

// ScheduleAction is the workflow start a schedule issues each time it fires.
// Build it with ScheduleWorkflow, or ScheduleNamedWorkflow for a workflow
// defined outside the Go SDK.
type ScheduleAction struct {
	// WorkflowType is the workflow's wire name.
	WorkflowType string
	// TaskQueue is the queue the started runs use.
	TaskQueue string
	// ExecutionTimeout and RunTimeout bound each started run in whole
	// seconds. Zero leaves them unset.
	ExecutionTimeout time.Duration
	RunTimeout       time.Duration

	arguments []any
	hasInput  bool
}

// ScheduleWorkflow returns an action that starts ref on taskQueue with input.
func ScheduleWorkflow[In, Out any](ref durableworkflow.WorkflowRef[In, Out], taskQueue string, input In) (ScheduleAction, error) {
	if reflect.TypeFor[In]().Kind() != reflect.Struct {
		return ScheduleAction{}, errors.New("workflow input type must be a struct")
	}
	return ScheduleAction{WorkflowType: ref.Name(), TaskQueue: taskQueue, arguments: []any{input}, hasInput: true}, nil
}

// ScheduleNamedWorkflow returns an action that starts a workflow by its wire
// name with positional arguments.
func ScheduleNamedWorkflow(name, taskQueue string, arguments ...any) ScheduleAction {
	if arguments == nil {
		arguments = []any{}
	}
	return ScheduleAction{WorkflowType: name, TaskQueue: taskQueue, arguments: arguments, hasInput: true}
}

// ScheduleOptions creates a schedule with CreateSchedule.
type ScheduleOptions struct {
	// ID names the schedule in the client's namespace, 1 to 128
	// characters. Empty lets the Server generate one.
	ID string
	// Spec says when the schedule fires. It must have a cron expression or
	// an interval.
	Spec ScheduleSpec
	// Action is the workflow start the schedule issues.
	Action ScheduleAction
	// OverlapPolicy applies when a fire finds the last run still open.
	// Empty uses ScheduleOverlapSkip.
	OverlapPolicy ScheduleOverlapPolicy
	// Jitter delays each fire by a random amount up to this many whole
	// seconds, at most an hour.
	Jitter time.Duration
	// MaxRuns stops the schedule after this many fires. Zero has no limit.
	MaxRuns int
	// Memo and SearchAttributes are copied to the started runs.
	Memo             map[string]any
	SearchAttributes map[string]any
	// Paused creates the schedule paused. Resume starts it.
	Paused bool
	// Note is recorded with the schedule, at most 1000 characters.
	Note string
}

// ScheduleUpdate changes an existing schedule. Nil fields stay unchanged; a
// set field is sent even when it holds its zero value.
type ScheduleUpdate struct {
	Spec             *ScheduleSpec
	Action           *ScheduleAction
	OverlapPolicy    *ScheduleOverlapPolicy
	Jitter           *time.Duration
	MaxRuns          *int
	Memo             map[string]any
	SearchAttributes map[string]any
	Note             *string
}

// ScheduleHandle names one schedule in its client's namespace. Its methods
// each send one request and don't retry it.
type ScheduleHandle struct {
	ID     string
	client *Client
}

// ScheduleDescription is the Server's view of a schedule.
type ScheduleDescription struct {
	ID            string
	Status        ScheduleStatus
	Spec          ScheduleSpec
	Action        ScheduleActionDescription
	OverlapPolicy ScheduleOverlapPolicy
	Note          string
	Jitter        time.Duration
	// MaxRuns and RemainingActions are zero when the schedule has no limit.
	MaxRuns          int
	RemainingActions int
	FiresCount       int
	FailuresCount    int
	// The times are zero when the Server reports none.
	NextFireAt  time.Time
	LastFiredAt time.Time
	PausedAt    time.Time
	CreatedAt   time.Time
	UpdatedAt   time.Time
	// LatestWorkflowID is the workflow the schedule started last.
	LatestWorkflowID string
	Memo             map[string]any
	SearchAttributes map[string]any
}

// ScheduleActionDescription is the workflow start a described schedule
// issues. The input stays on the Server.
type ScheduleActionDescription struct {
	WorkflowType     string
	TaskQueue        string
	ExecutionTimeout time.Duration
	RunTimeout       time.Duration
}

// ScheduleListOptions filters and pages ListSchedules. The zero value lists
// every schedule in the client's namespace.
type ScheduleListOptions struct {
	// Status keeps active or paused schedules. Empty keeps both.
	Status ScheduleStatus
	// WorkflowType keeps schedules that start this workflow wire name.
	WorkflowType string
	// Query is a visibility query over schedules, at most 2048 bytes.
	Query string
	// PageSize is the most schedules a page holds, from 1 to 200. Zero uses
	// the Server's default.
	PageSize int
	// NextPageToken continues a listing from SchedulePage.NextPageToken with
	// the same filters.
	NextPageToken string
}

// SchedulePage is one page of ListSchedules.
type SchedulePage struct {
	Schedules []ScheduleDescription
	// NextPageToken is empty on the last page.
	NextPageToken string
}

// ScheduleTriggerResult reports a manual fire. Outcome is "triggered",
// "buffered", "buffer_full" or "skipped".
type ScheduleTriggerResult struct {
	Outcome     string
	WorkflowID  string
	RunID       string
	Reason      string
	BufferDepth int
}

// ScheduleBackfillResult reports a backfill.
type ScheduleBackfillResult struct {
	Outcome        string
	FiresAttempted int
}

// ScheduleHistoryOptions pages History.
type ScheduleHistoryOptions struct {
	// Limit is the most events a page holds, from 1 to 500. Zero uses the
	// Server's default of 100.
	Limit int
	// AfterSequence continues after this sequence, such as
	// ScheduleHistoryPage.NextCursor.
	AfterSequence int64
}

// ScheduleHistoryPage is one page of a schedule's audit history, oldest
// first.
type ScheduleHistoryPage struct {
	Events []ScheduleHistoryEvent
	// HasMore reports another page; pass NextCursor as AfterSequence.
	HasMore    bool
	NextCursor int64
}

// ScheduleHistoryEvent is one schedule lifecycle event, such as
// ScheduleCreated, SchedulePaused or ScheduleTriggered.
type ScheduleHistoryEvent struct {
	Sequence           int64
	EventType          string
	RecordedAt         time.Time
	WorkflowInstanceID string
	WorkflowRunID      string
	Payload            map[string]any
}

// Schedule binds a schedule ID to c. It makes no request.
func (c *Client) Schedule(id string) (*ScheduleHandle, error) {
	if c == nil || c.http == nil {
		return nil, errors.New("schedule handle requires a configured client")
	}
	if err := validScheduleID(id); err != nil {
		return nil, err
	}
	return &ScheduleHandle{ID: id, client: c}, nil
}

// CreateSchedule creates a schedule and returns its handle. The Server
// refuses an ID already in use.
func (c *Client) CreateSchedule(ctx context.Context, options ScheduleOptions) (*ScheduleHandle, error) {
	const operation = "create schedule"
	if c == nil || c.http == nil {
		return nil, errors.New("create schedule requires a configured client")
	}
	if options.ID != "" {
		if err := validScheduleID(options.ID); err != nil {
			return nil, err
		}
	}
	if len(options.Spec.CronExpressions) == 0 && len(options.Spec.Intervals) == 0 {
		return nil, errors.New("a schedule spec needs a cron expression or an interval")
	}
	body := map[string]any{}
	spec, err := options.Spec.wire()
	if err != nil {
		return nil, err
	}
	body["spec"] = spec
	action, err := c.scheduleActionWire(options.Action)
	if err != nil {
		return nil, err
	}
	body["action"] = action
	if options.ID != "" {
		body["schedule_id"] = options.ID
	}
	fields := ScheduleUpdate{Memo: options.Memo, SearchAttributes: options.SearchAttributes}
	if options.OverlapPolicy != "" {
		fields.OverlapPolicy = &options.OverlapPolicy
	}
	if options.Jitter != 0 {
		fields.Jitter = &options.Jitter
	}
	if options.MaxRuns != 0 {
		fields.MaxRuns = &options.MaxRuns
	}
	if options.Note != "" {
		fields.Note = &options.Note
	}
	if err := fields.wire(body); err != nil {
		return nil, err
	}
	if options.Paused {
		body["paused"] = true
	}
	var response struct {
		ScheduleID string `json:"schedule_id"`
	}
	if err := c.request(ctx, operation, http.MethodPost, "/api/schedules", body, &response); err != nil {
		return nil, err
	}
	if response.ScheduleID == "" || (options.ID != "" && response.ScheduleID != options.ID) {
		return nil, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_schedule_identity"}
	}
	return &ScheduleHandle{ID: response.ScheduleID, client: c}, nil
}

// ListSchedules returns one page of schedules in the client's namespace.
func (c *Client) ListSchedules(ctx context.Context, options ScheduleListOptions) (SchedulePage, error) {
	const operation = "list schedules"
	if c == nil || c.http == nil {
		return SchedulePage{}, errors.New("list schedules requires a configured client")
	}
	query := url.Values{}
	if options.Status != "" {
		query.Set("status", string(options.Status))
	}
	if options.WorkflowType != "" {
		query.Set("workflow_type", options.WorkflowType)
	}
	if options.Query != "" {
		if !utf8.ValidString(options.Query) || len(options.Query) > 2048 {
			return SchedulePage{}, errors.New("schedule query must be UTF-8 of at most 2048 bytes")
		}
		query.Set("query", options.Query)
	}
	if options.PageSize != 0 {
		if options.PageSize < 1 || options.PageSize > maxListPageSize {
			return SchedulePage{}, fmt.Errorf("schedule page size must be from 1 to %d", maxListPageSize)
		}
		query.Set("page_size", strconv.Itoa(options.PageSize))
	}
	if options.NextPageToken != "" {
		query.Set("next_page_token", options.NextPageToken)
	}
	path := "/api/schedules"
	if encoded := query.Encode(); encoded != "" {
		path += "?" + encoded
	}
	var response struct {
		Schedules     []scheduleWire `json:"schedules"`
		NextPageToken *string        `json:"next_page_token"`
	}
	if err := c.request(ctx, operation, http.MethodGet, path, nil, &response); err != nil {
		return SchedulePage{}, err
	}
	page := SchedulePage{Schedules: make([]ScheduleDescription, 0, len(response.Schedules))}
	for _, item := range response.Schedules {
		page.Schedules = append(page.Schedules, item.description())
	}
	if response.NextPageToken != nil {
		page.NextPageToken = *response.NextPageToken
	}
	return page, nil
}

// Describe returns the Server's view of the schedule.
func (h *ScheduleHandle) Describe(ctx context.Context) (ScheduleDescription, error) {
	var response scheduleWire
	if err := h.call(ctx, "describe schedule", http.MethodGet, "", nil, &response); err != nil {
		return ScheduleDescription{}, err
	}
	return response.description(), nil
}

// Update changes the fields set in update.
func (h *ScheduleHandle) Update(ctx context.Context, update ScheduleUpdate) error {
	body := map[string]any{}
	if update.Spec != nil {
		spec, err := update.Spec.wire()
		if err != nil {
			return err
		}
		body["spec"] = spec
	}
	if update.Action != nil {
		if h == nil || h.client == nil || h.client.http == nil {
			return errors.New("update schedule requires a configured handle")
		}
		action, err := h.client.scheduleActionWire(*update.Action)
		if err != nil {
			return err
		}
		body["action"] = action
	}
	if err := update.wire(body); err != nil {
		return err
	}
	return h.call(ctx, "update schedule", http.MethodPut, "", body, nil)
}

// Pause stops the schedule from firing until Resume. Runs it already
// started keep running. Note is recorded with the pause and may be empty.
func (h *ScheduleHandle) Pause(ctx context.Context, note string) error {
	return h.control(ctx, "pause schedule", "/pause", note)
}

// Resume lets a paused schedule fire again.
func (h *ScheduleHandle) Resume(ctx context.Context, note string) error {
	return h.control(ctx, "resume schedule", "/resume", note)
}

// Trigger fires the schedule now. A non-empty overlap policy applies to this
// fire only.
func (h *ScheduleHandle) Trigger(ctx context.Context, overlap ScheduleOverlapPolicy) (ScheduleTriggerResult, error) {
	body := map[string]any{}
	if overlap != "" {
		body["overlap_policy"] = string(overlap)
	}
	var response struct {
		Outcome     string `json:"outcome"`
		WorkflowID  string `json:"workflow_id"`
		RunID       string `json:"run_id"`
		Reason      string `json:"reason"`
		BufferDepth int    `json:"buffer_depth"`
	}
	if err := h.call(ctx, "trigger schedule", http.MethodPost, "/trigger", body, &response); err != nil {
		return ScheduleTriggerResult{}, err
	}
	return ScheduleTriggerResult(response), nil
}

// Backfill fires the schedule for every time it would have fired in
// [start, end). An overlap policy, if not empty, applies to these fires.
func (h *ScheduleHandle) Backfill(ctx context.Context, start, end time.Time, overlap ScheduleOverlapPolicy) (ScheduleBackfillResult, error) {
	if start.IsZero() || end.IsZero() || !end.After(start) {
		return ScheduleBackfillResult{}, errors.New("schedule backfill needs a start before its end")
	}
	body := map[string]any{
		"start_time": start.UTC().Format(time.RFC3339Nano),
		"end_time":   end.UTC().Format(time.RFC3339Nano),
	}
	if overlap != "" {
		body["overlap_policy"] = string(overlap)
	}
	var response struct {
		Outcome        string `json:"outcome"`
		FiresAttempted int    `json:"fires_attempted"`
	}
	if err := h.call(ctx, "backfill schedule", http.MethodPost, "/backfill", body, &response); err != nil {
		return ScheduleBackfillResult{}, err
	}
	return ScheduleBackfillResult(response), nil
}

// Delete removes the schedule. Runs it already started keep running, and
// its history stays readable.
func (h *ScheduleHandle) Delete(ctx context.Context) error {
	return h.call(ctx, "delete schedule", http.MethodDelete, "", nil, nil)
}

// History returns one page of the schedule's audit history, which outlives
// a deleted schedule.
func (h *ScheduleHandle) History(ctx context.Context, options ScheduleHistoryOptions) (ScheduleHistoryPage, error) {
	if options.Limit < 0 || options.Limit > 500 || options.AfterSequence < 0 {
		return ScheduleHistoryPage{}, errors.New("schedule history limit must be from 1 to 500 and its cursor non-negative")
	}
	query := url.Values{}
	if options.Limit != 0 {
		query.Set("limit", strconv.Itoa(options.Limit))
	}
	if options.AfterSequence != 0 {
		query.Set("after_sequence", strconv.FormatInt(options.AfterSequence, 10))
	}
	suffix := "/history"
	if encoded := query.Encode(); encoded != "" {
		suffix += "?" + encoded
	}
	var response struct {
		Events []struct {
			Sequence           int64          `json:"sequence"`
			EventType          string         `json:"event_type"`
			RecordedAt         string         `json:"recorded_at"`
			WorkflowInstanceID string         `json:"workflow_instance_id"`
			WorkflowRunID      string         `json:"workflow_run_id"`
			Payload            map[string]any `json:"payload"`
		} `json:"events"`
		HasMore    bool   `json:"has_more"`
		NextCursor *int64 `json:"next_cursor"`
	}
	if err := h.call(ctx, "read schedule history", http.MethodGet, suffix, nil, &response); err != nil {
		return ScheduleHistoryPage{}, err
	}
	page := ScheduleHistoryPage{HasMore: response.HasMore, Events: make([]ScheduleHistoryEvent, 0, len(response.Events))}
	if response.NextCursor != nil {
		page.NextCursor = *response.NextCursor
	}
	for _, event := range response.Events {
		page.Events = append(page.Events, ScheduleHistoryEvent{
			Sequence: event.Sequence, EventType: event.EventType, RecordedAt: scheduleTime(event.RecordedAt),
			WorkflowInstanceID: event.WorkflowInstanceID, WorkflowRunID: event.WorkflowRunID, Payload: event.Payload,
		})
	}
	return page, nil
}

func (h *ScheduleHandle) control(ctx context.Context, operation, suffix, note string) error {
	body := map[string]any{}
	if note != "" {
		if !utf8.ValidString(note) || utf8.RuneCountInString(note) > 1000 {
			return errors.New("schedule note must be UTF-8 of at most 1000 characters")
		}
		body["note"] = note
	}
	return h.call(ctx, operation, http.MethodPost, suffix, body, nil)
}

func (h *ScheduleHandle) call(ctx context.Context, operation, method, suffix string, body, output any) error {
	if h == nil || h.client == nil || h.client.http == nil {
		return errors.New(operation + " requires a configured handle")
	}
	if err := validScheduleID(h.ID); err != nil {
		return err
	}
	var discard json.RawMessage
	if output == nil {
		output = &discard
	}
	return h.client.request(ctx, operation, method, "/api/schedules/"+url.PathEscape(h.ID)+suffix, body, output)
}

func validScheduleID(id string) error {
	if strings.TrimSpace(id) != id || id == "" || !utf8.ValidString(id) || utf8.RuneCountInString(id) > 128 {
		return errors.New("schedule ID must be 1 to 128 UTF-8 characters without surrounding spaces")
	}
	return nil
}

func (spec ScheduleSpec) wire() (map[string]any, error) {
	wire := map[string]any{}
	if len(spec.CronExpressions) > 0 {
		for _, expression := range spec.CronExpressions {
			if strings.TrimSpace(expression) == "" {
				return nil, errors.New("schedule cron expressions must not be empty")
			}
		}
		wire["cron_expressions"] = spec.CronExpressions
	}
	if len(spec.Intervals) > 0 {
		intervals := make([]map[string]string, 0, len(spec.Intervals))
		for _, interval := range spec.Intervals {
			if interval.Every < time.Second || interval.Every%time.Second != 0 || interval.Offset < 0 || interval.Offset%time.Second != 0 {
				return nil, errors.New("schedule intervals must be whole seconds, at least one second, with a non-negative offset")
			}
			entry := map[string]string{"every": isoSeconds(interval.Every)}
			if interval.Offset > 0 {
				entry["offset"] = isoSeconds(interval.Offset)
			}
			intervals = append(intervals, entry)
		}
		wire["intervals"] = intervals
	}
	if spec.Timezone != "" {
		wire["timezone"] = spec.Timezone
	}
	return wire, nil
}

func (c *Client) scheduleActionWire(action ScheduleAction) (map[string]any, error) {
	name := names.TrimWire(action.WorkflowType)
	if !names.Valid(name) {
		return nil, errors.New("schedule workflow type must be a UTF-8 wire name of 1 to 255 bytes")
	}
	wire := map[string]any{"workflow_type": name}
	if action.TaskQueue != "" {
		queue := names.TrimWire(action.TaskQueue)
		if !names.Valid(queue) {
			return nil, errors.New("schedule task queue must be a UTF-8 name of 1 to 255 bytes")
		}
		wire["task_queue"] = queue
	}
	arguments := action.arguments
	if !action.hasInput {
		arguments = []any{}
	}
	// The started run decodes the input at the workflow input boundary.
	input, err := c.encodeArguments(payload.WorkflowInput, arguments)
	if err != nil {
		return nil, err
	}
	wire["input"] = input
	for field, timeout := range map[string]time.Duration{
		"execution_timeout_seconds": action.ExecutionTimeout, "run_timeout_seconds": action.RunTimeout,
	} {
		if timeout == 0 {
			continue
		}
		if timeout < time.Second || timeout%time.Second != 0 {
			return nil, errors.New("schedule run timeouts must be whole seconds")
		}
		wire[field] = int64(timeout / time.Second)
	}
	return wire, nil
}

// wire adds the scalar fields set in update to body. Spec and Action are
// encoded by the caller.
func (update ScheduleUpdate) wire(body map[string]any) error {
	if update.OverlapPolicy != nil {
		body["overlap_policy"] = string(*update.OverlapPolicy)
	}
	if update.Jitter != nil {
		jitter := *update.Jitter
		if jitter < 0 || jitter > time.Hour || jitter%time.Second != 0 {
			return errors.New("schedule jitter must be whole seconds up to an hour")
		}
		body["jitter_seconds"] = int64(jitter / time.Second)
	}
	if update.MaxRuns != nil {
		if *update.MaxRuns < 1 {
			return errors.New("schedule max runs must be at least 1")
		}
		body["max_runs"] = *update.MaxRuns
	}
	if update.Memo != nil {
		body["memo"] = update.Memo
	}
	if update.SearchAttributes != nil {
		body["search_attributes"] = update.SearchAttributes
	}
	if update.Note != nil {
		if !utf8.ValidString(*update.Note) || utf8.RuneCountInString(*update.Note) > 1000 {
			return errors.New("schedule note must be UTF-8 of at most 1000 characters")
		}
		body["note"] = *update.Note
	}
	return nil
}

type scheduleWire struct {
	ScheduleID string `json:"schedule_id"`
	Status     string `json:"status"`
	Spec       struct {
		CronExpressions []string `json:"cron_expressions"`
		Intervals       []struct {
			Every  string `json:"every"`
			Offset string `json:"offset"`
		} `json:"intervals"`
		Timezone string `json:"timezone"`
	} `json:"spec"`
	Action struct {
		WorkflowType            string `json:"workflow_type"`
		TaskQueue               string `json:"task_queue"`
		ExecutionTimeoutSeconds int64  `json:"execution_timeout_seconds"`
		RunTimeoutSeconds       int64  `json:"run_timeout_seconds"`
	} `json:"action"`
	OverlapPolicy    string         `json:"overlap_policy"`
	Note             string         `json:"note"`
	JitterSeconds    int64          `json:"jitter_seconds"`
	MaxRuns          int            `json:"max_runs"`
	RemainingActions int            `json:"remaining_actions"`
	FiresCount       int            `json:"fires_count"`
	FailuresCount    int            `json:"failures_count"`
	NextFireAt       string         `json:"next_fire_at"`
	LastFiredAt      string         `json:"last_fired_at"`
	PausedAt         string         `json:"paused_at"`
	CreatedAt        string         `json:"created_at"`
	UpdatedAt        string         `json:"updated_at"`
	LatestWorkflowID string         `json:"latest_workflow_instance_id"`
	Memo             map[string]any `json:"memo"`
	SearchAttributes map[string]any `json:"search_attributes"`
}

func (wire scheduleWire) description() ScheduleDescription {
	description := ScheduleDescription{
		ID: wire.ScheduleID, Status: ScheduleStatus(wire.Status), OverlapPolicy: ScheduleOverlapPolicy(wire.OverlapPolicy),
		Note: wire.Note, Jitter: time.Duration(wire.JitterSeconds) * time.Second, MaxRuns: wire.MaxRuns,
		RemainingActions: wire.RemainingActions, FiresCount: wire.FiresCount, FailuresCount: wire.FailuresCount,
		NextFireAt: scheduleTime(wire.NextFireAt), LastFiredAt: scheduleTime(wire.LastFiredAt),
		PausedAt: scheduleTime(wire.PausedAt), CreatedAt: scheduleTime(wire.CreatedAt), UpdatedAt: scheduleTime(wire.UpdatedAt),
		LatestWorkflowID: wire.LatestWorkflowID, Memo: wire.Memo, SearchAttributes: wire.SearchAttributes,
		Action: ScheduleActionDescription{
			WorkflowType: wire.Action.WorkflowType, TaskQueue: wire.Action.TaskQueue,
			ExecutionTimeout: time.Duration(wire.Action.ExecutionTimeoutSeconds) * time.Second,
			RunTimeout:       time.Duration(wire.Action.RunTimeoutSeconds) * time.Second,
		},
		Spec: ScheduleSpec{CronExpressions: wire.Spec.CronExpressions, Timezone: wire.Spec.Timezone},
	}
	for _, interval := range wire.Spec.Intervals {
		description.Spec.Intervals = append(description.Spec.Intervals, ScheduleInterval{
			Every: isoDuration(interval.Every), Offset: isoDuration(interval.Offset),
		})
	}
	return description
}

func scheduleTime(text string) time.Time {
	if text == "" {
		return time.Time{}
	}
	parsed, err := time.Parse(time.RFC3339Nano, text)
	if err != nil {
		return time.Time{}
	}
	return parsed
}

func isoSeconds(duration time.Duration) string {
	return "PT" + strconv.FormatInt(int64(duration/time.Second), 10) + "S"
}

// isoDuration reads the Server's ISO 8601 durations, P[nY][nM][nW][nD]
// [T[nH][nM][nS]], with its fixed lengths: a year is 365 days and a month
// 30. Text it can't read gives zero.
func isoDuration(text string) time.Duration {
	text = strings.TrimSpace(text)
	body, ok := strings.CutPrefix(text, "P")
	if !ok || body == "" {
		return 0
	}
	date, clock, hasClock := strings.Cut(body, "T")
	if hasClock && clock == "" {
		return 0
	}
	day := 24 * time.Hour
	total, ok := isoParts(date, []isoUnit{{'Y', 365 * day}, {'M', 30 * day}, {'W', 7 * day}, {'D', day}})
	if !ok {
		return 0
	}
	if hasClock {
		clockTotal, ok := isoParts(clock, []isoUnit{{'H', time.Hour}, {'M', time.Minute}, {'S', time.Second}})
		if !ok {
			return 0
		}
		total += clockTotal
	}
	return total
}

type isoUnit struct {
	designator byte
	length     time.Duration
}

func isoParts(section string, units []isoUnit) (time.Duration, bool) {
	var total time.Duration
	next := 0
	for section != "" {
		end := 0
		for end < len(section) && section[end] >= '0' && section[end] <= '9' {
			end++
		}
		if end == 0 || end == len(section) {
			return 0, false
		}
		value, err := strconv.ParseInt(section[:end], 10, 64)
		if err != nil {
			return 0, false
		}
		designator := section[end]
		found := false
		for next < len(units) {
			unit := units[next]
			next++
			if unit.designator == designator {
				total += time.Duration(value) * unit.length
				found = true
				break
			}
		}
		if !found {
			return 0, false
		}
		section = section[end+1:]
	}
	return total, true
}
