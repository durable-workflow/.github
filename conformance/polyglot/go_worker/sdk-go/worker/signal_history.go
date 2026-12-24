package worker

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"time"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	payloadcodec "go.durable-workflow.com/sdk/payload"
)

type signalPayload struct {
	SignalName string          `json:"signal_name"`
	WaitID     string          `json:"signal_wait_id"`
	SignalID   string          `json:"signal_id"`
	CommandID  string          `json:"workflow_command_id"`
	RunID      string          `json:"workflow_run_id"`
	WorkflowID string          `json:"workflow_instance_id"`
	Arguments  json.RawMessage `json:"arguments"`
	Value      json.RawMessage `json:"value"`
	Stream     string          `json:"stream_key"`
	Previous   *int            `json:"previous_position"`
	Position   int             `json:"new_position"`
}

type signalStep struct {
	name    string
	receipt *signalReceipt
	// message is the signal that receipt names. If the workflow gets a
	// cancellation at the wait instead, it's still unread.
	message *workflowMessage
	// opened and openedSequence record when the wait opened. It can't
	// resolve before that.
	opened         time.Time
	openedSequence int
}

// resolution is when the signal resolved its wait: the receipt, or the
// opening of a wait that took an earlier receipt.
func (signal *signalStep) resolution() time.Time {
	return later(signal.opened, signal.receipt.at)
}

func (r *workflowReplay) awaitSignal(name string, destination any, source workflowcontext.Source) error {
	_, err := r.awaitSignalReceipt(name, destination, source)
	return err
}

// awaitSignalReceipt is awaitSignal that also returns the history sequence
// of the SignalReceived event it bound.
func (r *workflowReplay) awaitSignalReceipt(name string, destination any, source workflowcontext.Source) (int, error) {
	if err := r.canRun(); err != nil {
		return 0, err
	}
	scope := r.takeScope()
	if scope != rootScope && r.peekSignal(name) == nil {
		// A signal that arrived earlier opens no wait, so it needs no member.
		if err := r.scopeMember(scope, signalWaitMember); err != nil {
			return 0, err
		}
	}
	if err := r.beforeSchedule("signal", scope, source); err != nil {
		return 0, err
	}
	if receipt := r.takeSignal(name); receipt != nil {
		return receipt.sequence, r.decodeSignal(receipt, destination)
	}
	if r.cursor == len(r.steps) {
		return 0, r.yield(&workflowCommand{
			Type: "open_signal_wait", Sequence: r.nextSequence(), SignalName: name, source: source,
			scopeCommand: memberScope(scope),
		})
	}
	step := r.steps[r.cursor]
	if step.signal == nil {
		return 0, r.wrongCommand("signal", step.kind(), source)
	}
	if step.signal.name != name {
		r.fault = shapeMismatch(r.cursor+1, "signal "+name, "signal "+step.signal.name,
			"signal_wait_identity_mismatch", "workflow changed the signal name", source)
		return 0, r.fault
	}
	if err := r.sameScope(step, scope, "signal", source); err != nil {
		return 0, err
	}
	if err := r.atWait(step, "signal", source); err != nil {
		return 0, err
	}
	if step.waitStop != nil {
		return 0, r.raiseStoppedWait(step)
	}
	if step.resolved.IsZero() {
		return 0, r.yield(nil)
	}
	if err := r.decodeSignal(step.signal.receipt, destination); err != nil {
		return 0, err
	}
	return step.signal.receipt.sequence, r.advance(step.resolved)
}

func (reader replayPayloadReader) signalArguments(ctx context.Context, arguments json.RawMessage) ([]avro.Value, bool, error) {
	envelope, err := parseReplayEnvelope(arguments)
	if err != nil {
		return nil, false, err
	}
	value, blob, err := reader.openEnvelope(ctx, payloadcodec.SignalInput, envelope)
	if err != nil {
		return nil, false, err
	}
	items, ok := value.Items()
	if !ok {
		return nil, false, errors.New("signal arguments must be an Avro array")
	}
	if reader.codec.Protector == nil || len(blob) < 16 {
		return items, false, nil
	}
	// The first four base64 groups contain the complete Avro frame header.
	var header [12]byte
	n, err := base64.StdEncoding.Decode(header[:], []byte(blob[:16]))
	return items, err == nil && avro.IsProtectedValue(header[:n]), nil
}
