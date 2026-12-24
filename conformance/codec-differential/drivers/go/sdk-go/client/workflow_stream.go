package client

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/streamname"
)

// Workflow stream limits from the Server's workflow-streams contract,
// version 1.
const (
	// MaxWorkflowStreamReadItems is the most items one read returns.
	MaxWorkflowStreamReadItems = 500
	// MaxWorkflowStreamAppendItems is the most items one client append sends.
	MaxWorkflowStreamAppendItems = 500
	// MaxWorkflowStreamWait is the longest a read waits for new items.
	MaxWorkflowStreamWait = 60 * time.Second
	// MaxWorkflowStreamPendingItems is the highest backlog limit an append
	// can ask for, and the Server's default.
	MaxWorkflowStreamPendingItems = 10000
	// MaxWorkflowStreamRetention is the longest a closed stream can be kept.
	MaxWorkflowStreamRetention = 30 * 24 * time.Hour
)

// WorkflowStreamStatus is a stream's lifecycle state.
type WorkflowStreamStatus string

const (
	// WorkflowStreamOpen accepts appends.
	WorkflowStreamOpen WorkflowStreamStatus = "open"
	// WorkflowStreamClosed ended normally.
	WorkflowStreamClosed WorkflowStreamStatus = "closed"
	// WorkflowStreamErrored ended with its producer's error reason.
	WorkflowStreamErrored WorkflowStreamStatus = "errored"
)

// WorkflowStreamDescription is a stream's lifecycle, offsets and backlog.
// LastOffset is -1 before the first item.
type WorkflowStreamDescription struct {
	Name           string               `json:"stream_name"`
	Status         WorkflowStreamStatus `json:"status"`
	LastOffset     int64                `json:"last_offset"`
	TotalItems     int64                `json:"total_items"`
	PendingItems   int64                `json:"pending_items"`
	OpenedAt       time.Time            `json:"opened_at"`
	LastAppendedAt time.Time            `json:"last_appended_at"`
	ClosedAt       time.Time            `json:"closed_at"`
	ErrorReason    string               `json:"error_reason"`
	// Retention is how long the Server keeps a closed stream. Zero is the
	// Server's default of one hour.
	Retention time.Duration `json:"-"`
}

// Terminal reports whether the stream is closed or errored.
func (d WorkflowStreamDescription) Terminal() bool {
	return d.Status == WorkflowStreamClosed || d.Status == WorkflowStreamErrored
}

func (d *WorkflowStreamDescription) UnmarshalJSON(data []byte) error {
	type plain WorkflowStreamDescription
	var wire struct {
		plain
		OpenedAt         *time.Time `json:"opened_at"`
		LastAppendedAt   *time.Time `json:"last_appended_at"`
		ClosedAt         *time.Time `json:"closed_at"`
		ErrorReason      *string    `json:"error_reason"`
		RetentionSeconds *int64     `json:"retention_seconds"`
	}
	if err := json.Unmarshal(data, &wire); err != nil {
		return err
	}
	*d = WorkflowStreamDescription(wire.plain)
	for _, field := range []struct {
		from *time.Time
		to   *time.Time
	}{{wire.OpenedAt, &d.OpenedAt}, {wire.LastAppendedAt, &d.LastAppendedAt}, {wire.ClosedAt, &d.ClosedAt}} {
		if field.from != nil {
			*field.to = *field.from
		}
	}
	if wire.ErrorReason != nil {
		d.ErrorReason = *wire.ErrorReason
	}
	if wire.RetentionSeconds != nil {
		d.Retention = time.Duration(*wire.RetentionSeconds) * time.Second
	}
	return nil
}

// WorkflowStreamItem is one durable item at its zero-based offset.
type WorkflowStreamItem struct {
	Offset int64
	// PayloadReference is an external payload reference the SDK does not
	// open. An item has a payload or a reference.
	PayloadReference string
	PayloadCodec     string
	IdempotencyKey   string
	ItemType         string
	ContentType      string
	// Origin is "workflow" for an item the run emitted and "external" for
	// one a client appended.
	Origin          string
	OriginReference string
	EmittedAt       time.Time

	payload    avro.Value
	hasPayload bool
}

// HasPayload reports whether the item carries an inline payload.
func (item WorkflowStreamItem) HasPayload() bool { return item.hasPayload }

// Decode decodes the item's inline payload into out.
func (item WorkflowStreamItem) Decode(out any) error {
	if !item.hasPayload {
		return errors.New("workflow stream item has no inline payload")
	}
	return item.payload.Decode(out)
}

// Payload returns the item's inline payload as plain Go values: nil, bool,
// int64, float64, string, []byte, []any or map[string]any.
func (item WorkflowStreamItem) Payload() any {
	if !item.hasPayload {
		return nil
	}
	return item.payload.Interface()
}

// WorkflowStreamPage is one window of a read. Delivery is at least once:
// store NextOffset only after the page's effects are durable.
type WorkflowStreamPage struct {
	Stream     WorkflowStreamDescription
	Items      []WorkflowStreamItem
	NextOffset int64
	// Terminal reports that the stream ended and the read reached its end.
	Terminal bool
}

// WorkflowStreamReadOptions bound a read. MaxItems defaults to 100 and is
// capped at 500. Wait long-polls for items, up to 60 seconds, when none are
// available yet; zero returns at once.
type WorkflowStreamReadOptions struct {
	MaxItems int
	Wait     time.Duration
}

// WorkflowStreamAppendItem is one item for a client append. Set Payload, or
// PayloadReference for a payload already in external storage. An item
// whose IdempotencyKey the stream already holds keeps its first offset.
type WorkflowStreamAppendItem struct {
	Payload          any
	PayloadReference string
	ItemType         string
	ContentType      string
	IdempotencyKey   string
}

// WorkflowStreamAppendOptions bound an append. MaxPendingItems, when
// positive, refuses the append with stream_full once the stream's unread
// backlog would pass it. It is at most 10000, the Server's default.
type WorkflowStreamAppendOptions struct {
	MaxPendingItems int
}

// WorkflowStreamAppendResult reports where an append's items landed.
// Deduped counts items whose idempotency key the stream already held.
type WorkflowStreamAppendResult struct {
	Stream          WorkflowStreamDescription
	AcceptedOffsets []int64
	Accepted        int
	Deduped         int
}

// WorkflowStreamHandle addresses one stream of one run.
type WorkflowStreamHandle struct {
	WorkflowID string
	RunID      string
	Name       string
	client     *Client
}

// WorkflowStream returns a handle for a run's named output stream. It does
// not contact the Server. A run opens a stream on its first append.
func (c *Client) WorkflowStream(workflowID, runID, name string) (*WorkflowStreamHandle, error) {
	if c == nil || c.http == nil {
		return nil, errors.New("workflow streams require a client")
	}
	if workflowID == "" || runID == "" {
		return nil, errors.New("workflow streams need a workflow ID and run ID")
	}
	if err := streamname.Check(name); err != nil {
		return nil, err
	}
	return &WorkflowStreamHandle{WorkflowID: workflowID, RunID: runID, Name: name, client: c}, nil
}

// ListWorkflowStreams lists the streams a run has opened.
func (c *Client) ListWorkflowStreams(ctx context.Context, workflowID, runID string) ([]WorkflowStreamDescription, error) {
	if c == nil || c.http == nil {
		return nil, errors.New("workflow streams require a client")
	}
	if workflowID == "" || runID == "" {
		return nil, errors.New("workflow streams need a workflow ID and run ID")
	}
	var response struct {
		Streams []WorkflowStreamDescription `json:"streams"`
	}
	if err := c.request(ctx, "list workflow streams", http.MethodGet, workflowStreamsPath(workflowID, runID), nil, &response); err != nil {
		return nil, err
	}
	if response.Streams == nil {
		response.Streams = []WorkflowStreamDescription{}
	}
	return response.Streams, nil
}

func workflowStreamsPath(workflowID, runID string) string {
	return "/api/workflows/" + url.PathEscape(workflowID) + "/runs/" + url.PathEscape(runID) + "/streams"
}

func (h *WorkflowStreamHandle) path(suffix string) string {
	return workflowStreamsPath(h.WorkflowID, h.RunID) + "/" + url.PathEscape(h.Name) + suffix
}

// Describe returns the stream's lifecycle, offsets and backlog.
func (h *WorkflowStreamHandle) Describe(ctx context.Context) (WorkflowStreamDescription, error) {
	var response struct {
		Stream WorkflowStreamDescription `json:"stream"`
	}
	err := h.client.request(ctx, "describe workflow stream", http.MethodGet, h.path(""), nil, &response)
	return response.Stream, err
}

// Read returns the items from offset from, inclusive.
func (h *WorkflowStreamHandle) Read(ctx context.Context, from int64, options WorkflowStreamReadOptions) (WorkflowStreamPage, error) {
	const operation = "read workflow stream"
	if from < 0 {
		return WorkflowStreamPage{}, errors.New("workflow stream offset must not be negative")
	}
	if options.MaxItems < 0 || options.Wait < 0 {
		return WorkflowStreamPage{}, errors.New("workflow stream read options must not be negative")
	}
	if options.Wait%time.Second != 0 {
		return WorkflowStreamPage{}, errors.New("workflow stream wait must be whole seconds")
	}
	maxItems := options.MaxItems
	if maxItems == 0 {
		maxItems = 100
	}
	maxItems = min(maxItems, MaxWorkflowStreamReadItems)
	wait := min(options.Wait, MaxWorkflowStreamWait)
	query := url.Values{}
	query.Set("from", strconv.FormatInt(from, 10))
	query.Set("max_items", strconv.Itoa(maxItems))
	query.Set("wait_seconds", strconv.FormatInt(int64(wait/time.Second), 10))
	var response struct {
		Stream     WorkflowStreamDescription `json:"stream"`
		Items      []workflowStreamWireItem  `json:"items"`
		NextOffset int64                     `json:"next_offset"`
		Terminal   bool                      `json:"terminal"`
	}
	transport := h.client.http
	if wait > 0 {
		transport = transport.WithMinimumTimeout(wait + 10*time.Second)
	}
	err := clientError(transport.Request(ctx, operation, http.MethodGet, h.path("/items?"+query.Encode()),
		"X-Durable-Workflow-Control-Plane-Version", "2", nil, &response))
	if err != nil {
		return WorkflowStreamPage{}, err
	}
	page := WorkflowStreamPage{Stream: response.Stream, NextOffset: response.NextOffset, Terminal: response.Terminal,
		Items: make([]WorkflowStreamItem, 0, len(response.Items))}
	for _, wire := range response.Items {
		item, err := wire.item(h.client.payloadCodec.DecodeOptions)
		if err != nil {
			return WorkflowStreamPage{}, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_workflow_stream_item", cause: err}
		}
		page.Items = append(page.Items, item)
	}
	return page, nil
}

type workflowStreamWireItem struct {
	Offset           int64           `json:"offset"`
	Payload          json.RawMessage `json:"payload"`
	PayloadReference *string         `json:"payload_reference"`
	PayloadCodec     *string         `json:"payload_codec"`
	IdempotencyKey   *string         `json:"idempotency_key"`
	ItemType         *string         `json:"item_type"`
	ContentType      *string         `json:"content_type"`
	Origin           *string         `json:"origin"`
	OriginReference  *string         `json:"origin_reference"`
	EmittedAt        *time.Time      `json:"emitted_at"`
}

func (wire workflowStreamWireItem) item(decode avro.DecodeOptions) (WorkflowStreamItem, error) {
	text := func(value *string) string {
		if value == nil {
			return ""
		}
		return *value
	}
	item := WorkflowStreamItem{
		Offset: wire.Offset, PayloadReference: text(wire.PayloadReference), PayloadCodec: text(wire.PayloadCodec),
		IdempotencyKey: text(wire.IdempotencyKey), ItemType: text(wire.ItemType), ContentType: text(wire.ContentType),
		Origin: text(wire.Origin), OriginReference: text(wire.OriginReference),
	}
	if wire.EmittedAt != nil {
		item.EmittedAt = *wire.EmittedAt
	}
	if len(wire.Payload) == 0 || string(wire.Payload) == "null" {
		return item, nil
	}
	var envelope struct {
		Codec string `json:"codec"`
		Blob  string `json:"blob"`
	}
	if err := json.Unmarshal(wire.Payload, &envelope); err != nil || envelope.Blob == "" {
		return item, fmt.Errorf("item at offset %d has no Avro payload envelope", wire.Offset)
	}
	if envelope.Codec != "" && envelope.Codec != "avro" {
		return item, fmt.Errorf("item at offset %d uses payload codec %q", wire.Offset, envelope.Codec)
	}
	value, err := decode.DecodeBlob(envelope.Blob)
	if err != nil {
		return item, fmt.Errorf("item at offset %d: %w", wire.Offset, err)
	}
	item.payload, item.hasPayload = value, true
	return item, nil
}

// Append adds items to the stream as one batch, opening the stream if
// needed. A client append is an external producer: give items stable
// idempotency keys so a retried append keeps their first offsets.
func (h *WorkflowStreamHandle) Append(ctx context.Context, options WorkflowStreamAppendOptions, items ...WorkflowStreamAppendItem) (WorkflowStreamAppendResult, error) {
	if h.client.payloadCodec.Protector != nil {
		return WorkflowStreamAppendResult{}, errors.New("workflow streams do not support payload protection")
	}
	if len(items) == 0 || len(items) > MaxWorkflowStreamAppendItems {
		return WorkflowStreamAppendResult{}, fmt.Errorf("a workflow stream append takes 1 to %d items", MaxWorkflowStreamAppendItems)
	}
	if options.MaxPendingItems < 0 || options.MaxPendingItems > MaxWorkflowStreamPendingItems {
		return WorkflowStreamAppendResult{}, fmt.Errorf("max pending items must be 1 to %d", MaxWorkflowStreamPendingItems)
	}
	wire := make([]map[string]any, 0, len(items))
	for index, item := range items {
		encoded, err := encodeWorkflowStreamItem(item)
		if err != nil {
			return WorkflowStreamAppendResult{}, fmt.Errorf("workflow stream item %d: %w", index, err)
		}
		wire = append(wire, encoded)
	}
	body := map[string]any{"items": wire}
	if options.MaxPendingItems > 0 {
		body["max_pending_items"] = options.MaxPendingItems
	}
	var response struct {
		Stream          WorkflowStreamDescription `json:"stream"`
		AcceptedOffsets []int64                   `json:"accepted_offsets"`
		Accepted        int                       `json:"accepted"`
		Deduped         int                       `json:"deduped"`
	}
	if err := h.client.request(ctx, "append workflow stream", http.MethodPost, h.path("/items"), body, &response); err != nil {
		return WorkflowStreamAppendResult{}, err
	}
	return WorkflowStreamAppendResult(response), nil
}

func encodeWorkflowStreamItem(item WorkflowStreamAppendItem) (map[string]any, error) {
	wire := map[string]any{}
	switch {
	case item.PayloadReference != "" && item.Payload != nil:
		return nil, errors.New("set a payload or a payload reference, not both")
	case item.PayloadReference != "":
		wire["payload_reference"] = item.PayloadReference
	default:
		value, err := avro.ValueOf(item.Payload)
		if err != nil {
			return nil, err
		}
		blob, err := avro.EncodeBlob(value)
		if err != nil {
			return nil, err
		}
		wire["payload"] = map[string]string{"codec": "avro", "blob": blob}
		wire["payload_codec"] = "avro"
	}
	for key, value := range map[string]string{
		"item_type": item.ItemType, "content_type": item.ContentType, "idempotency_key": item.IdempotencyKey,
	} {
		if value != "" {
			wire[key] = value
		}
	}
	return wire, nil
}

// Close ends the stream normally. Readers can read its items until
// retention passes; zero keeps the Server's default of one hour.
func (h *WorkflowStreamHandle) Close(ctx context.Context, retention time.Duration) (WorkflowStreamDescription, error) {
	return h.finish(ctx, "", retention)
}

// Fail ends the stream with an error reason readers see.
func (h *WorkflowStreamHandle) Fail(ctx context.Context, reason string, retention time.Duration) (WorkflowStreamDescription, error) {
	if err := streamname.Reason(reason); err != nil {
		return WorkflowStreamDescription{}, err
	}
	return h.finish(ctx, reason, retention)
}

func (h *WorkflowStreamHandle) finish(ctx context.Context, reason string, retention time.Duration) (WorkflowStreamDescription, error) {
	body := map[string]any{}
	if reason != "" {
		body["error_reason"] = reason
	}
	if retention != 0 {
		seconds, err := streamname.Retention(retention)
		if err != nil {
			return WorkflowStreamDescription{}, err
		}
		body["retention_seconds"] = seconds
	}
	var response struct {
		Stream WorkflowStreamDescription `json:"stream"`
	}
	err := h.client.request(ctx, "close workflow stream", http.MethodPost, h.path("/close"), body, &response)
	return response.Stream, err
}
