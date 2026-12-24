package client

import (
	"context"
	"errors"
	"math"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
)

// VersionUsageState classifies an open run's recorded decision for one
// change point against a proposed minimum version.
type VersionUsageState string

// Version usage states. Legacy runs recorded a version below the minimum,
// current runs one at or above it. Unknown runs have no usable decision: see
// VersionUsageRun.UnknownReason.
const (
	VersionUsageLegacy  VersionUsageState = "legacy"
	VersionUsageCurrent VersionUsageState = "current"
	VersionUsageUnknown VersionUsageState = "unknown"
)

// VersionUsageOptions selects the open runs WorkflowVersionUsage reports.
type VersionUsageOptions struct {
	// WorkflowType is the exact workflow wire name, 1 to 255 bytes.
	WorkflowType string
	// ChangeID is the exact change ID passed to workflow.GetVersion, 1 to
	// 1024 bytes.
	ChangeID string
	// MinVersion is the proposed minimum supported version. It must fit in
	// a signed 32-bit integer.
	MinVersion int
	// State keeps only the runs in this state. Empty keeps every state.
	// Counts always cover every state.
	State VersionUsageState
	// PageSize is the most runs a page holds, from 1 to 200. Zero uses the
	// Server's default of 50.
	PageSize int
	// NextPageToken continues from VersionUsagePage.NextPageToken, with the
	// same WorkflowType, ChangeID, MinVersion and State. Empty reads the
	// first page.
	NextPageToken string
}

// VersionUsageCounts counts the open runs of the workflow type in each
// state.
type VersionUsageCounts struct {
	Total   int
	Legacy  int
	Current int
	Unknown int
}

// VersionUsageRun is one open run and its recorded decision.
type VersionUsageRun struct {
	WorkflowID string
	RunID      string
	// Status is pending, running or waiting.
	Status durableworkflow.RunStatus
	State  VersionUsageState
	// RecordedVersion is the version the run recorded for the change point.
	// It is nil when State is unknown.
	RecordedVersion *int
	// UnknownReason says why State is unknown: "marker_absent" when the run
	// recorded no decision, "history_unavailable" when its history can't be
	// read, or "history_invalid" when its decisions are malformed or
	// conflict. It is empty for legacy and current runs.
	UnknownReason string
}

// VersionUsagePage is one page of a version usage report.
type VersionUsagePage struct {
	// Namespace is the namespace the Server read.
	Namespace string
	// Counts covers every open run of the workflow type when the first page
	// was read, before the State filter.
	Counts VersionUsageCounts
	// Runs holds the page's runs in ascending run ID order.
	Runs []VersionUsageRun
	// ThroughRunID is the greatest run ID the report covers, fixed by the
	// first page. It is empty when no run matched.
	ThroughRunID string
	// NextPageToken continues the report in
	// VersionUsageOptions.NextPageToken. It is empty on the last page.
	NextPageToken string
}

type versionUsageRunResponse struct {
	WorkflowID    string  `json:"instance_id"`
	RunID         string  `json:"run_id"`
	Status        string  `json:"status"`
	State         string  `json:"state"`
	Recorded      *int64  `json:"recorded_version"`
	UnknownReason *string `json:"unknown_reason"`
}

func (r versionUsageRunResponse) run(minimum int) (VersionUsageRun, bool) {
	run := VersionUsageRun{
		WorkflowID: r.WorkflowID, RunID: r.RunID, Status: durableworkflow.RunStatus(r.Status),
		State: VersionUsageState(r.State), UnknownReason: optional(r.UnknownReason),
	}
	switch run.Status {
	case durableworkflow.RunStatusPending, durableworkflow.RunStatusRunning, durableworkflow.RunStatusWaiting:
	default:
		return VersionUsageRun{}, false
	}
	if r.WorkflowID == "" || r.RunID == "" {
		return VersionUsageRun{}, false
	}
	if r.Recorded == nil {
		switch run.UnknownReason {
		case "marker_absent", "history_unavailable", "history_invalid":
			return run, run.State == VersionUsageUnknown
		}
		return VersionUsageRun{}, false
	}
	if *r.Recorded < math.MinInt32 || *r.Recorded > math.MaxInt32 || r.UnknownReason != nil {
		return VersionUsageRun{}, false
	}
	recorded := int(*r.Recorded)
	run.RecordedVersion = &recorded
	if (recorded < minimum) != (run.State == VersionUsageLegacy) || (run.State != VersionUsageLegacy && run.State != VersionUsageCurrent) {
		return VersionUsageRun{}, false
	}
	return run, true
}

// WorkflowVersionUsage reports which open runs of a workflow type still
// depend on versions of one change point below a proposed minimum, so that
// the branches for those versions can be removed once no run needs them.
// Pass the page's NextPageToken in VersionUsageOptions.NextPageToken, with
// the same filters, to read the next page.
//
// The report is a live read, not a deployment fence: runs that start, close
// or record a decision between pages can change the counts and pages. An
// unknown run doesn't mean the run is safe to drop, so keep a branch while
// any run is legacy or unknown.
//
// It needs an operator or admin token. Options are checked before any request. A response that doesn't match the query
// or whose counts, order or page token don't hold together returns an
// *Error with Code "invalid_version_usage".
func (c *Client) WorkflowVersionUsage(ctx context.Context, options VersionUsageOptions) (VersionUsagePage, error) {
	const operation = "read workflow version usage"
	if c == nil || c.http == nil {
		return VersionUsagePage{}, errors.New("workflow version usage requires a configured client")
	}
	for _, field := range []struct {
		value string
		limit int
	}{{options.WorkflowType, 255}, {options.ChangeID, 1024}} {
		if !utf8.ValidString(field.value) || len(field.value) > field.limit || strings.TrimSpace(field.value) == "" {
			return VersionUsagePage{}, errors.New("version usage needs a UTF-8 workflow type of 1 to 255 bytes and change ID of 1 to 1024 bytes")
		}
	}
	if options.MinVersion < math.MinInt32 || options.MinVersion > math.MaxInt32 {
		return VersionUsagePage{}, errors.New("version usage minimum must fit in a signed 32-bit integer")
	}
	switch options.State {
	case "", VersionUsageLegacy, VersionUsageCurrent, VersionUsageUnknown:
	default:
		return VersionUsagePage{}, errors.New("version usage state must be legacy, current or unknown")
	}
	if options.PageSize < 0 || options.PageSize > 200 || !utf8.ValidString(options.NextPageToken) {
		return VersionUsagePage{}, errors.New("version usage page size must be 0 to 200, with a UTF-8 page token")
	}
	limit := options.PageSize
	if limit == 0 {
		limit = 50
	}
	query := url.Values{}
	query.Set("workflow_type", options.WorkflowType)
	query.Set("change_id", options.ChangeID)
	query.Set("min_version", strconv.Itoa(options.MinVersion))
	query.Set("limit", strconv.Itoa(limit))
	if options.State != "" {
		query.Set("state", string(options.State))
	}
	if options.NextPageToken != "" {
		query.Set("cursor", options.NextPageToken)
	}
	var response struct {
		Schema       *int                                           `json:"schema_version"`
		Namespace    string                                         `json:"namespace"`
		WorkflowType string                                         `json:"workflow_type"`
		ChangeID     string                                         `json:"change_id"`
		MinVersion   *int64                                         `json:"min_version"`
		State        *string                                        `json:"state"`
		Consistency  string                                         `json:"consistency"`
		Through      *string                                        `json:"through_run_id"`
		Counts       *struct{ Total, Legacy, Current, Unknown int } `json:"counts"`
		Runs         *[]versionUsageRunResponse                     `json:"runs"`
		Limit        int                                            `json:"limit"`
		Returned     *int                                           `json:"returned_count"`
		HasMore      *bool                                          `json:"has_more"`
		Next         *string                                        `json:"next_cursor"`
	}
	if err := c.request(ctx, operation, http.MethodGet, "/api/workflow-version-usage?"+query.Encode(), nil, &response); err != nil {
		return VersionUsagePage{}, err
	}
	invalid := &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_version_usage"}
	counts := response.Counts
	if response.Schema == nil || *response.Schema != 1 || response.Consistency != "live" ||
		response.Namespace != c.http.Namespace() || response.WorkflowType != options.WorkflowType ||
		response.ChangeID != options.ChangeID || response.MinVersion == nil || *response.MinVersion != int64(options.MinVersion) ||
		optional(response.State) != string(options.State) || (response.State != nil && *response.State == "") ||
		response.Limit != limit || counts == nil || response.Runs == nil || response.Returned == nil || response.HasMore == nil ||
		counts.Legacy < 0 || counts.Current < 0 || counts.Unknown < 0 ||
		counts.Total != counts.Legacy+counts.Current+counts.Unknown ||
		*response.Returned != len(*response.Runs) || *response.Returned > limit ||
		*response.HasMore != (response.Next != nil) || (response.Next != nil && *response.Next == "") ||
		(*response.HasMore && (*response.Returned == 0 || optional(response.Next) == options.NextPageToken)) ||
		(response.Through == nil && counts.Total != 0) || (response.Through != nil && *response.Through == "") {
		return VersionUsagePage{}, invalid
	}
	page := VersionUsagePage{
		Namespace: response.Namespace, ThroughRunID: optional(response.Through), NextPageToken: optional(response.Next),
		Counts: VersionUsageCounts{Total: counts.Total, Legacy: counts.Legacy, Current: counts.Current, Unknown: counts.Unknown},
		Runs:   make([]VersionUsageRun, 0, len(*response.Runs)),
	}
	remaining := map[VersionUsageState]int{
		VersionUsageLegacy: counts.Legacy, VersionUsageCurrent: counts.Current, VersionUsageUnknown: counts.Unknown,
	}
	previous := ""
	for _, entry := range *response.Runs {
		run, ok := entry.run(options.MinVersion)
		if !ok || (options.State != "" && run.State != options.State) || run.RunID <= previous ||
			run.RunID > page.ThroughRunID {
			return VersionUsagePage{}, invalid
		}
		if remaining[run.State]--; remaining[run.State] < 0 {
			return VersionUsagePage{}, invalid
		}
		previous = run.RunID
		page.Runs = append(page.Runs, run)
	}
	return page, nil
}
