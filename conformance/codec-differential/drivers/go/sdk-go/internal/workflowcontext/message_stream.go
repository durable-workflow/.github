package workflowcontext

import (
	"errors"

	"go.durable-workflow.com/sdk/avro"
)

// Message is one message of an inbound message stream. Input is nil when
// the producer appended no input.
type Message struct {
	StreamName string
	MessageID  string
	Position   int64
	Input      *avro.Value
}

// WithMessageRuntime provides the replay's inbound message stream receiver.
// check decodes one message input into the caller's type, so a message that
// doesn't decode faults the workflow task before the batch is received.
func WithMessageRuntime(ctx Context, receive func(stream string, maxItems int, check func(*avro.Value) error, source Source) ([]Message, error)) Context {
	ctx.messages = receive
	return ctx
}

// ReceiveMessages waits for the first message of stream and returns up to
// maxItems messages in position order.
func ReceiveMessages(ctx Context, stream string, maxItems int, check func(*avro.Value) error, source Source) ([]Message, error) {
	if ctx.messages == nil {
		return nil, errors.New("message streams require an executing workflow outside parallel branches")
	}
	ctx.observe()
	return ctx.messages(stream, maxItems, check, source)
}
