package workflow

import (
	"errors"
	"reflect"
	"regexp"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// MaxMessageBatch is the most messages one ReceiveMessages call returns.
const MaxMessageBatch = 100

var messageStreamNamePattern = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

// Message is one message of an inbound message stream, in the order the
// Server assigned. Position is 1 for a stream's first message. Input is the
// zero value when the producer appended no input.
type Message[In any] struct {
	StreamName string
	MessageID  string
	Position   int64
	Input      In
}

// ReceiveMessages waits until the stream has a message the workflow hasn't
// received, then returns up to maxItems (1 to MaxMessageBatch) of them in
// position order. Each message is returned once per workflow instance: the
// Server drops a repeated message ID, and the worker reports the position
// it received through on the workflow task completion, which carries over
// to the run a continue-as-new starts, together with every message that
// wasn't received. Producers append with client.AppendMessage.
//
// The worker can't have a payload Protector. A message whose input
// doesn't decode into In fails the workflow task. Return any error promptly
// so the worker can join the coroutine at a task boundary.
func ReceiveMessages[In any](ctx Context, ref durableworkflow.MessageStreamRef[In], maxItems int) ([]Message[In], error) {
	return receiveMessages(ctx, ref, maxItems, workflowcontext.Caller())
}

// ReceiveMessage waits for the next message of the stream. It is
// ReceiveMessages with a batch of one.
func ReceiveMessage[In any](ctx Context, ref durableworkflow.MessageStreamRef[In]) (Message[In], error) {
	messages, err := receiveMessages(ctx, ref, 1, workflowcontext.Caller())
	if err != nil {
		return Message[In]{}, err
	}
	if len(messages) != 1 {
		return Message[In]{}, errors.New("message stream receive returned no message")
	}
	return messages[0], nil
}

func receiveMessages[In any](ctx Context, ref durableworkflow.MessageStreamRef[In], maxItems int, source workflowcontext.Source) ([]Message[In], error) {
	defer workflowcontext.Pause(ctx.state())()
	name := ref.Name()
	if !messageStreamNamePattern.MatchString(name) {
		return nil, errors.New("message stream name must be 1 to 128 letters, digits, periods, underscores, colons or hyphens")
	}
	if maxItems < 1 || maxItems > MaxMessageBatch {
		return nil, errors.New("message stream batch size must be between 1 and 100")
	}
	if reflect.TypeFor[In]().Kind() != reflect.Struct {
		return nil, errors.New("message stream input must be a struct")
	}
	decode := func(value *avro.Value, in *In) error {
		if value == nil {
			return nil
		}
		return value.Decode(in)
	}
	received, err := workflowcontext.ReceiveMessages(ctx.state(), name, maxItems, func(value *avro.Value) error {
		var in In
		return decode(value, &in)
	}, source)
	if err != nil {
		return nil, err
	}
	messages := make([]Message[In], len(received))
	for i, message := range received {
		messages[i] = Message[In]{StreamName: message.StreamName, MessageID: message.MessageID, Position: message.Position}
		if err := decode(message.Input, &messages[i].Input); err != nil {
			return nil, err
		}
	}
	return messages, nil
}
