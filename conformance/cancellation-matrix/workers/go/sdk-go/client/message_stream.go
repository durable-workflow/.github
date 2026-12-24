package client

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"reflect"
	"regexp"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/payload"
)

var (
	messageStreamNamePattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)
	messageIDPattern         = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,191}$`)
)

// MessageAppend is the Server's receipt for a message that AppendMessage
// added to a workflow instance's inbound message stream.
type MessageAppend struct {
	// RunID is the run the Server delivered the message to. It is empty
	// for a duplicate.
	RunID string
	// Position is the message's position in its stream, starting at 1. A
	// duplicate returns the position of the message it repeats.
	Position int64
	// CursorPosition is the position through which workflow code had
	// received the stream when the Server answered.
	CursorPosition int64
	// Duplicate is true when the stream already held the message ID with
	// the same input. The Server doesn't deliver a duplicate again.
	Duplicate bool
}

// AppendMessage appends input to the named inbound message stream of the
// handle's workflow instance, which workflow code reads with
// workflow.ReceiveMessages. The Server assigns the next position and
// delivers the message to the instance's current run. messageID is the
// producer's key of 1 to 191 letters, digits, periods, underscores, colons
// or hyphens: appending it again with the same input returns the original
// position with Duplicate set, and with other input fails with code
// message_identity_conflict. A closed run fails with run_not_active.
//
// The client can't have a payload Protector, since the Server delivers message
// input to workflow code unprotected.
func AppendMessage[In, Out any](ctx context.Context, h *Handle[Out], ref durableworkflow.MessageStreamRef[In], messageID string, input In) (MessageAppend, error) {
	const operation = "append message"
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) {
		return MessageAppend{}, errors.New("append message requires a workflow handle")
	}
	stream := ref.Name()
	if !messageStreamNamePattern.MatchString(stream) {
		return MessageAppend{}, errors.New("message stream name must be 1 to 128 letters, digits, periods, underscores, colons or hyphens")
	}
	if !messageIDPattern.MatchString(messageID) {
		return MessageAppend{}, errors.New("message ID must be 1 to 191 letters, digits, periods, underscores, colons or hyphens")
	}
	if reflect.TypeFor[In]().Kind() != reflect.Struct {
		return MessageAppend{}, errors.New("message input must be a struct")
	}
	c := h.client
	if c.payloadCodec.Protector != nil {
		return MessageAppend{}, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "message_stream_payload_unprotected"}
	}
	arguments, err := c.encodeArguments(payload.SignalInput, []any{input})
	if err != nil {
		return MessageAppend{}, err
	}
	request := struct {
		MessageID string              `json:"message_id"`
		Input     payloadEnvelope     `json:"input"`
		Trace     *tracewire.Envelope `json:"observability_context,omitempty"`
	}{MessageID: messageID, Input: arguments, Trace: c.traceContext(ctx, "message_stream_append")}
	var receipt struct {
		Accepted       bool   `json:"accepted"`
		Duplicate      bool   `json:"duplicate"`
		WorkflowID     string `json:"workflow_id"`
		RunID          string `json:"run_id"`
		StreamName     string `json:"stream_name"`
		MessageID      string `json:"message_id"`
		Position       int64  `json:"position"`
		CursorPosition int64  `json:"cursor_position"`
	}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/message-streams/" + url.PathEscape(stream) + "/messages"
	if err := c.request(ctx, operation, http.MethodPost, path, request, &receipt); err != nil {
		return MessageAppend{}, err
	}
	if !receipt.Accepted || receipt.WorkflowID != h.WorkflowID || receipt.StreamName != stream || receipt.MessageID != messageID ||
		receipt.Position < 1 || (!receipt.Duplicate && receipt.RunID == "") {
		return MessageAppend{}, &Error{Operation: operation, Endpoint: c.http.Endpoint(), Code: "invalid_message_receipt"}
	}
	return MessageAppend{RunID: receipt.RunID, Position: receipt.Position, CursorPosition: receipt.CursorPosition, Duplicate: receipt.Duplicate}, nil
}
