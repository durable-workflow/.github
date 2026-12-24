package worker

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"regexp"
	"slices"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/workflow"
)

const (
	// messageStreamSignal delivers inbound message stream messages and
	// cursor checkpoints.
	messageStreamSignal       = names.MessageStreamSignal
	messageStreamSchema       = "durable-workflow.v2.message-stream.message"
	messageStreamCursorSchema = "durable-workflow.v2.message-stream.cursor"
	messageStreamsCapability  = "message_streams"
)

var messageStreamNamePattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

// streamInbox is a replay's view of the run's inbound message streams: the
// delivered messages workflow code hasn't received, the position through
// which it received each stream, and the position an open receive waits
// after.
type streamInbox struct {
	pending map[string][]streamMessage
	cursors map[string]int64
	waits   map[string]int64
	// receipts are the runtime signal's SignalReceived events, by sequence,
	// and absorbed counts those a receive has taken.
	receipts []streamReceipt
	absorbed int
	// known has the streams that history names.
	known map[string]bool
}

type streamReceipt struct {
	sequence int
	argument avro.Value
}

type streamMessage struct {
	workflowcontext.Message
	// sequence is the history sequence of the SignalReceived event that
	// delivered the message.
	sequence int
}

// streamDelivery is the argument of the runtime signal: a message, or the
// cursor checkpoint a run that continued as new hands to its successor.
type streamDelivery struct {
	Schema   string `json:"schema"`
	Stream   string `json:"stream_name"`
	ID       string `json:"message_id"`
	Position *int64 `json:"position"`
	Through  *int64 `json:"through_position"`
	Envelope *struct {
		Codec string `json:"codec"`
		Blob  string `json:"blob"`
	} `json:"payload_envelope"`
}

type messageStreamCursor struct {
	Stream  string `json:"stream_name"`
	Through int64  `json:"through_position"`
}

type messageStreamWait struct {
	Stream string `json:"stream_name"`
	After  int64  `json:"after_position"`
}

// messageStreamCompletion is what a workflow task completion reports about
// the run's message streams: each stream's received position, and the
// position an open receive waits after.
type messageStreamCompletion struct {
	Cursors []messageStreamCursor `json:"message_stream_cursors,omitempty"`
	Waits   []messageStreamWait   `json:"message_stream_waits,omitempty"`
}

func newStreamInbox() *streamInbox {
	return &streamInbox{pending: map[string][]streamMessage{}, cursors: map[string]int64{}, waits: map[string]int64{}, known: map[string]bool{}}
}

// seedStreamInbox reads the runtime signal's receipts, and applies the
// cursor checkpoints that history delivers to a run that another run
// continued as new. The Server delivers them before any message, and a
// receive's wait starts after the checkpoint whether or not a workflow task
// has applied it yet.
func seedStreamInbox(ctx context.Context, reader replayPayloadReader, history []historyEvent) *streamInbox {
	inbox := newStreamInbox()
	for _, event := range history {
		if event.Kind != "SignalReceived" {
			continue
		}
		var receipt signalPayload
		if json.Unmarshal(event.Payload, &receipt) != nil || receipt.SignalName != messageStreamSignal {
			continue
		}
		arguments, _, err := reader.signalArguments(ctx, receipt.Arguments)
		if err != nil || len(arguments) != 1 {
			continue
		}
		inbox.receipts = append(inbox.receipts, streamReceipt{sequence: event.Sequence, argument: arguments[0]})
		var delivery streamDelivery
		if arguments[0].Decode(&delivery) != nil {
			continue
		}
		inbox.known[delivery.Stream] = true
		if delivery.Schema == messageStreamCursorSchema {
			inbox.checkpoint(delivery)
		}
	}
	return inbox
}

func (inbox *streamInbox) checkpoint(delivery streamDelivery) {
	if !messageStreamNamePattern.MatchString(delivery.Stream) || delivery.Through == nil || *delivery.Through < 0 {
		return
	}
	through := *delivery.Through
	inbox.cursors[delivery.Stream] = max(inbox.cursors[delivery.Stream], through)
	inbox.pending[delivery.Stream] = slices.DeleteFunc(inbox.pending[delivery.Stream], func(message streamMessage) bool {
		return message.Position <= through
	})
}

// accept takes one runtime signal argument. A message at or below the
// stream's cursor, or one already pending by position or ID, is a repeated
// delivery and is dropped. An argument that isn't a message or checkpoint is
// ignored, as the PHP, Python and Rust SDKs ignore it.
func (inbox *streamInbox) accept(ctx context.Context, reader replayPayloadReader, value avro.Value, sequence int) error {
	var delivery streamDelivery
	if value.Decode(&delivery) != nil || !messageStreamNamePattern.MatchString(delivery.Stream) {
		return nil
	}
	switch delivery.Schema {
	case messageStreamCursorSchema:
		inbox.checkpoint(delivery)
		return nil
	case messageStreamSchema:
	default:
		return nil
	}
	if delivery.ID == "" || delivery.Position == nil || *delivery.Position < 1 || delivery.Envelope == nil {
		return nil
	}
	envelope, err := json.Marshal(delivery.Envelope)
	if err != nil {
		return err
	}
	arguments, protected, err := reader.signalArguments(ctx, envelope)
	if err == nil && protected {
		err = errors.New("message stream input is protected")
	}
	if err == nil && len(arguments) > 1 {
		err = errors.New("Go message stream messages carry at most one input argument")
	}
	if err != nil {
		return &workflowHistoryDecodeError{event: "SignalReceived", sequence: sequence, reason: "payload_type_mismatch", cause: err}
	}
	position, stream := *delivery.Position, delivery.Stream
	if position <= inbox.cursors[stream] || slices.ContainsFunc(inbox.pending[stream], func(message streamMessage) bool {
		return message.Position == position || message.MessageID == delivery.ID
	}) {
		return nil
	}
	message := streamMessage{Message: workflowcontext.Message{StreamName: stream, MessageID: delivery.ID, Position: position}, sequence: sequence}
	if len(arguments) == 1 {
		message.Input = &arguments[0]
	}
	queue := append(inbox.pending[stream], message)
	slices.SortStableFunc(queue, func(left, right streamMessage) int {
		return int(left.Position - right.Position)
	})
	inbox.pending[stream] = queue
	return nil
}

// completion lists every stream's received position and every open
// receive's wait, by stream name. Native ignores a cursor that doesn't move.
func (inbox *streamInbox) completion() messageStreamCompletion {
	var completion messageStreamCompletion
	if inbox == nil {
		return completion
	}
	for _, stream := range slices.Sorted(maps.Keys(inbox.cursors)) {
		completion.Cursors = append(completion.Cursors, messageStreamCursor{Stream: stream, Through: inbox.cursors[stream]})
	}
	for _, stream := range slices.Sorted(maps.Keys(inbox.waits)) {
		completion.Waits = append(completion.Waits, messageStreamWait{Stream: stream, After: inbox.waits[stream]})
	}
	return completion
}

// receiveMessages is the replay side of workflow.ReceiveMessages. Each
// message arrives as the runtime signal, so the receive takes the messages
// delivered while the workflow didn't wait, and otherwise opens a signal
// wait for the runtime signal, as the Rust SDK does.
func (r *workflowReplay) receiveMessages(stream string, maxItems int, check func(*avro.Value) error, source workflowcontext.Source) ([]workflowcontext.Message, error) {
	if err := r.canRun(); err != nil {
		return nil, err
	}
	if !messageStreamNamePattern.MatchString(stream) || maxItems < 1 || maxItems > workflow.MaxMessageBatch {
		return nil, errors.New("message stream receive requires a valid stream name and a batch of 1 to 100")
	}
	if !r.offline && r.cursor == len(r.steps) {
		if err := r.refuseUncovered("message streams", "read from"); err != nil {
			return nil, err
		}
	}
	scope := r.operationScope
	take := func() error {
		r.operationScope = scope
		var value avro.Value
		sequence, err := r.awaitSignalReceipt(messageStreamSignal, &value, source)
		if err != nil {
			return err
		}
		if err := r.inbox.accept(r.taskContext, r.reader, value, sequence); err != nil {
			r.fault = err
			return err
		}
		if r.cursor == 0 {
			return nil
		}
		// Native gives each signal wait one receipt. When the receive's own
		// wait resolves, it also takes the messages received before the
		// wait's resolution, which the workflow task that resolved it read,
		// as the Rust SDK does. Native gives those receipts to later waits
		// too, which then return no new message.
		step := r.steps[r.cursor-1]
		if step.signal == nil || step.signal.name != messageStreamSignal || step.signal.receipt.sequence != sequence {
			return nil
		}
		resolution := max(step.signal.receipt.sequence, step.signal.openedSequence)
		for ; r.inbox.absorbed < len(r.inbox.receipts) && r.inbox.receipts[r.inbox.absorbed].sequence < resolution; r.inbox.absorbed++ {
			receipt := r.inbox.receipts[r.inbox.absorbed]
			if err := r.inbox.accept(r.taskContext, r.reader, receipt.argument, receipt.sequence); err != nil {
				r.fault = err
				return err
			}
		}
		return nil
	}
	for {
		for r.peekSignal(messageStreamSignal) != nil {
			if err := take(); err != nil {
				return nil, err
			}
		}
		if queue := r.inbox.pending[stream]; len(queue) != 0 {
			batch := queue[:min(maxItems, len(queue))]
			received := make([]workflowcontext.Message, len(batch))
			for i, message := range batch {
				if err := check(message.Input); err != nil {
					r.fault = &workflowHistoryDecodeError{event: "SignalReceived", sequence: message.sequence, reason: "payload_type_mismatch", cause: err}
					return nil, r.fault
				}
				received[i] = message.Message
			}
			r.inbox.pending[stream] = slices.Clone(queue[len(batch):])
			r.inbox.cursors[stream] = batch[len(batch)-1].Position
			delete(r.inbox.waits, stream)
			return received, nil
		}
		if !r.offline && !r.inbox.known[stream] {
			// The wait would send the stream's name, which the Server doesn't have.
			if err := r.refuseUncovered("message streams", "read from"); err != nil {
				return nil, err
			}
		}
		r.inbox.waits[stream] = r.inbox.cursors[stream]
		if err := take(); err != nil {
			return nil, err
		}
	}
}
