package client

import (
	"context"
	"encoding/json"
	"errors"
	"iter"
	"net/http"
	"net/url"
	"time"
)

// The largest history page size the Server accepts (1 to 1000).
const maxHistoryPageSize = 1000

// HistoryOptions pages Handle.History and Handle.HistoryEvents. The zero value
// reads from sequence 1 with the Server's default page size (100).
type HistoryOptions struct {
	// PageSize is the most events a page holds, from 1 to 1000. Zero uses
	// the Server's default of 100.
	PageSize int
	// NextPageToken continues reading from HistoryPage.NextPageToken.
	// Empty starts at sequence 1.
	NextPageToken string
	// WaitNewEvent asks the Server to hold a page that would be empty until
	// an event follows NextPageToken, for at most its long-poll timeout. A
	// page with events is answered at once. It doesn't follow an open run:
	// the page that reaches the end of the history has no NextPageToken to
	// wait after, so to follow a run, read its history again. When it is
	// set, a finite http.Client timeout must exceed the Server's long poll.
	WaitNewEvent bool
}

// HistoryPrincipal identifies the authenticated actor that triggered a history
// event when the Server recorded one.
type HistoryPrincipal struct {
	Type  string `json:"type,omitempty"`
	ID    string `json:"id,omitempty"`
	Label string `json:"label,omitempty"`
}

// HistoryEvent is one recorded event in a workflow run's durable history.
type HistoryEvent struct {
	// Sequence is the event's 1-based position in the run's history.
	Sequence int64
	// EventType is the recorded event name, such as WorkflowStarted or
	// ActivityCompleted.
	EventType string
	// Timestamp is when the Server recorded the event. It is zero when
	// omitted.
	Timestamp time.Time
	// Principal identifies the authenticated actor for the event, or nil
	// when none was recorded.
	Principal *HistoryPrincipal
	// FailureType names the failure of a failed, retried or timed out
	// activity attempt. It is empty for other events.
	FailureType string
	// TimeoutKind names the timeout behind a FailureType of ActivityTimedOut,
	// such as start_to_close, when the Server recorded it.
	TimeoutKind string
	// Payload holds the event's raw JSON payload object. Workflow and
	// activity values in it stay encoded.
	Payload json.RawMessage
}

// HistoryPage is one page of a workflow run's durable history.
type HistoryPage struct {
	// WorkflowID is the workflow instance ID reported by the Server.
	WorkflowID string
	// RunID is the workflow run ID reported by the Server.
	RunID string
	// Events holds the page's events in ascending sequence order.
	Events []HistoryEvent
	// NextPageToken continues reading in HistoryOptions.NextPageToken. It
	// is empty on the last page.
	NextPageToken string
	// Complete reports whether the run's event details remain available.
	// It is false when retention pruned the run's events (DetailsState is
	// "pruned").
	Complete bool
	// DetailsState reports retention pruning state when set, such as
	// "pruned".
	DetailsState string
}

type historyEventResponse struct {
	Sequence  *int64            `json:"sequence"`
	EventType string            `json:"event_type"`
	Timestamp *string           `json:"timestamp"`
	Principal *HistoryPrincipal `json:"principal"`
	Failure   string            `json:"failure_type"`
	Timeout   string            `json:"timeout_kind"`
	Payload   json.RawMessage   `json:"payload"`
}

// History reads one page of the selected run's durable history with one
// request (GET /api/workflows/{workflowID}/runs/{runID}/history). Pass the
// page's NextPageToken in HistoryOptions.NextPageToken to read the next page,
// or use HistoryEvents to iterate across every page.
//
// Options are checked before any request. An unknown run returns an *Error
// with Code "run_not_found" and StatusCode 404. A run whose history retention
// pruned answers with no events and Complete false. A response for another run, or
// whose sequences or page token don't hold together, returns an *Error with
// Code "invalid_history_page".
func (h *Handle[Out]) History(ctx context.Context, options HistoryOptions) (HistoryPage, error) {
	const operation = "read workflow history"
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return HistoryPage{}, errors.New("history requires a selected workflow run")
	}
	query := url.Values{}
	if err := setPaging(query, options.PageSize, maxHistoryPageSize, options.NextPageToken); err != nil {
		return HistoryPage{}, err
	}
	if options.WaitNewEvent {
		query.Set("wait_new_event", "1")
	}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID) + "/history"
	if encoded := query.Encode(); encoded != "" {
		path += "?" + encoded
	}
	var response struct {
		WorkflowID      string                  `json:"workflow_id"`
		RunID           string                  `json:"run_id"`
		Events          *[]historyEventResponse `json:"events"`
		NextPageToken   json.RawMessage         `json:"next_page_token"`
		HistoryComplete *bool                   `json:"history_complete"`
		DetailsState    string                  `json:"details_state"`
	}
	if err := h.client.request(ctx, operation, http.MethodGet, path, nil, &response); err != nil {
		return HistoryPage{}, err
	}
	invalid := &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_history_page"}
	token, ok := pageToken(response.NextPageToken)
	if !ok || response.Events == nil || response.WorkflowID != h.WorkflowID || response.RunID != h.RunID ||
		(options.PageSize > 0 && len(*response.Events) > options.PageSize) {
		return HistoryPage{}, invalid
	}
	complete := true
	if response.HistoryComplete != nil {
		complete = *response.HistoryComplete
	}
	page := HistoryPage{
		WorkflowID:    response.WorkflowID,
		RunID:         response.RunID,
		Events:        make([]HistoryEvent, 0, len(*response.Events)),
		NextPageToken: token,
		Complete:      complete,
		DetailsState:  response.DetailsState,
	}
	var previous int64
	for _, entry := range *response.Events {
		if entry.Sequence == nil || *entry.Sequence < 1 || *entry.Sequence <= previous || entry.EventType == "" {
			return HistoryPage{}, invalid
		}
		at, ok := listTime(entry.Timestamp)
		if !ok {
			return HistoryPage{}, invalid
		}
		previous = *entry.Sequence
		var payload json.RawMessage
		if len(entry.Payload) > 0 {
			payload = append(json.RawMessage(nil), entry.Payload...)
		}
		var principal *HistoryPrincipal
		if entry.Principal != nil {
			copyPrincipal := *entry.Principal
			principal = &copyPrincipal
		}
		page.Events = append(page.Events, HistoryEvent{
			Sequence:  *entry.Sequence,
			EventType: entry.EventType,
			Timestamp: at,
			Principal: principal, FailureType: entry.Failure, TimeoutKind: entry.Timeout,
			Payload: payload,
		})
	}
	return page, nil
}

// HistoryEvents yields every recorded event of the selected run, reading one
// page at a time with History and following each NextPageToken. It starts at
// options.NextPageToken when one is set. Each step yields one event and a nil
// error. A failed page yields a zero event and the error, then the sequence
// ends. A page token the Server repeats yields an *Error with Code
// "repeated_page_token". Breaking out of the loop stops further requests.
//
// It ends at the last event recorded so far, also while the run is open, and
// doesn't follow continue-as-new. A run whose history retention pruned yields
// nothing; History tells it apart with HistoryPage.Complete.
func (h *Handle[Out]) HistoryEvents(ctx context.Context, options HistoryOptions) iter.Seq2[HistoryEvent, error] {
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return func(yield func(HistoryEvent, error) bool) {
			yield(HistoryEvent{}, errors.New("history requires a selected workflow run"))
		}
	}
	return follow(h.client, "read workflow history", options.NextPageToken, func(token string) ([]HistoryEvent, string, error) {
		options.NextPageToken = token
		page, err := h.History(ctx, options)
		return page.Events, page.NextPageToken, err
	})
}
