package worker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// signalReceipt is a signal as its SignalReceived event records it.
type signalReceipt struct {
	signalPayload
	at        time.Time
	sequence  int
	arguments *[]avro.Value
}

type workflowUpdate struct {
	ID        string          `json:"update_id"`
	Name      string          `json:"update_name"`
	Arguments json.RawMessage `json:"arguments"`
	accepted  int
	answered  bool
	// failed is the exception class of a recorded failure.
	failed string
}

// ranHandler reports whether the worker that answered the update ran its
// handler. It didn't when it had none, or couldn't read the arguments.
func (update *workflowUpdate) ranHandler() bool {
	return update.failed != unknownUpdateClass && update.failed != undecodedUpdateClass
}

// workflowMessage is a signal or an update at the place in history where the
// Server applied it to the run. The workflow sees it from there on.
type workflowMessage struct {
	applied int
	taskID  string
	signal  *signalReceipt
	update  *workflowUpdate
	// kept marks a signal that came while no condition was open. An
	// AwaitSignal can still return it.
	kept bool
	// handled marks a signal whose handler ran.
	handled bool
	// late marks a signal that a Server before 3.77.0 applied while no
	// condition was open (see old_server.go).
	late bool
}

// messageLog collects a run's signals and updates from its history.
type messageLog struct {
	receipts map[string]*signalReceipt
	updates  map[string]*workflowUpdate
	messages []*workflowMessage
}

func newMessageLog() *messageLog {
	return &messageLog{receipts: make(map[string]*signalReceipt), updates: make(map[string]*workflowUpdate)}
}

func (log *messageLog) receiveSignal(event historyEvent, payload signalPayload) error {
	if payload.SignalID == "" || payload.SignalName == "" || event.Recorded.IsZero() || log.receipts[payload.SignalID] != nil {
		return errors.New("workflow history has an invalid or repeated signal receipt")
	}
	log.receipts[payload.SignalID] = &signalReceipt{signalPayload: payload, at: event.Recorded, sequence: event.Sequence}
	return nil
}

// applySignal gives a signal to the wait that took it, or keeps it as a
// message.
func (log *messageLog) applySignal(event historyEvent, payload signalPayload, steps []replayStep) error {
	receipt := log.receipts[payload.SignalID]
	if receipt == nil {
		return errors.New("workflow history applies a signal that it didn't receive")
	}
	delete(log.receipts, payload.SignalID)
	message := &workflowMessage{applied: event.Sequence, taskID: selectionTaskID(event.TaskID), signal: receipt}
	if step := signalWait(steps, payload.WaitID); step != nil && !step.lostSelection() {
		if step.signal.receipt != nil || step.signal.name != receipt.SignalName {
			return errors.New("workflow history applies a signal to another signal's wait")
		}
		if step.resolved.IsZero() {
			// A Server before 3.77.0 also recorded the signal's value, and its
			// signal stayed with the wait.
			if len(payload.Value) == 0 {
				log.takeEarliest(message, step.openedAt)
				message.kept = true
				step.signal.message = message
			}
			step.signal.receipt = message.signal
			step.resolved, step.resolvedAt = step.signal.resolution(), event.Sequence
		}
		// Otherwise the wait's cancellation was delivered. The signal stays
		// that wait's, and no later one takes it.
		return nil
	}
	message.kept, message.late = !conditionOpen(steps), appliedLate(payload, steps)
	log.messages = append(log.messages, message)
	return nil
}

// takeEarliest gives an open wait the first signal of its name that was applied
// since it opened. That one can name the wait of a race that was decided before.
// The signal that names this wait then takes its place.
func (log *messageLog) takeEarliest(message *workflowMessage, openedAt int) {
	for _, other := range log.messages {
		if other.signal != nil && other.signal.SignalName == message.signal.SignalName && other.applied > openedAt {
			message.signal, other.signal = other.signal, message.signal
			message.applied, other.applied = other.applied, message.applied
			return
		}
	}
}

// keepUnread keeps the signal of each wait at which the workflow got a
// cancellation instead. The next AwaitSignal or ReceiveMessages returns it.
func (log *messageLog) keepUnread(steps []replayStep) {
	for _, step := range steps {
		if step.signal == nil || step.signal.message == nil || step.cancellation == nil && step.scopeDelivery == nil {
			continue
		}
		message := step.signal.message
		step.signal.message = nil
		at := slices.IndexFunc(log.messages, func(other *workflowMessage) bool { return other.applied > message.applied })
		if at < 0 {
			at = len(log.messages)
		}
		log.messages = slices.Insert(log.messages, at, message)
	}
}

func conditionOpen(steps []replayStep) bool {
	return slices.ContainsFunc(steps, func(step replayStep) bool {
		return step.condition != nil && step.resolved.IsZero() && !step.lostSelection()
	})
}

func signalWait(steps []replayStep, id string) *replayStep {
	if id == "" {
		return nil
	}
	for index := len(steps) - 1; index >= 0; index-- {
		if steps[index].signal != nil && steps[index].id == id {
			return &steps[index]
		}
	}
	return nil
}

func (log *messageLog) recordUpdate(event historyEvent, steps []replayStep) error {
	var payload struct {
		workflowUpdate
		FailureID string `json:"failure_id"`
		Class     string `json:"exception_class"`
	}
	if err := json.Unmarshal(event.Payload, &payload); err != nil {
		return fmt.Errorf("decode %s at history sequence %d: %w", event.Kind, event.Sequence, err)
	}
	update := log.updates[payload.ID]
	if payload.ID == "" || (update == nil) != (event.Kind == "UpdateAccepted") {
		return fmt.Errorf("workflow history has an invalid %s at sequence %d", event.Kind, event.Sequence)
	}
	switch event.Kind {
	case "UpdateAccepted":
		accepted := payload.workflowUpdate
		accepted.accepted = event.Sequence
		log.updates[payload.ID] = &accepted
	case "UpdateApplied":
		log.messages = append(log.messages, &workflowMessage{applied: updateApplied(event, steps), taskID: selectionTaskID(event.TaskID), update: update})
	case "UpdateCompleted":
		update.answered = true
		if payload.FailureID != "" {
			update.failed = payload.Class
			if update.failed == "" {
				update.failed = failedUpdateClass
			}
		}
	}
	return nil
}

// undelivered names the signals that history received and hasn't applied.
func (log *messageLog) undelivered() map[string]bool {
	names := make(map[string]bool, len(log.receipts))
	for _, receipt := range log.receipts {
		names[receipt.SignalName] = true
	}
	return names
}

// runMessages shows the workflow the signals and updates that history applied
// before the next recorded step, in their order: it runs their handlers and
// keeps signals for AwaitSignal. If no step follows, that's
// everything applied so far. span is the number of steps that the workflow is
// about to leave, and a before other than zero stops earlier.
func (r *workflowReplay) runMessages(span, before int) error {
	for len(r.messages) != 0 {
		next := r.stepAfter(span)
		message := r.messages[0]
		if before != 0 && message.applied >= before || next < len(r.steps) && message.applied >= r.steps[next].openedAt {
			break
		}
		r.messages = r.messages[1:]
		r.nextStep = r.cursor
		for r.nextStep < len(r.steps) && r.steps[r.nextStep].openedAt <= message.applied {
			r.nextStep++
		}
		if err := r.runMessage(message); err != nil {
			if r.fault == nil {
				r.fault = err
			}
			return r.fault
		}
	}
	if span == 0 {
		r.skipHandlerRequests()
	}
	if r.handlerCancelledScope && len(r.messages) == 0 {
		// The Server delivers the scope's cancellation in the next task.
		r.handlerCancelledScope = false
		return r.suspend(nil)
	}
	return nil
}

// stepAfter is the index of the first recorded step after the next span ones
// that no handler authored.
func (r *workflowReplay) stepAfter(span int) int {
	next := r.cursor + span
	for next < len(r.steps) && r.handlerRequests[next] {
		next++
	}
	return next
}

func (r *workflowReplay) runMessage(message *workflowMessage) error {
	if message.update != nil {
		return r.runUpdate(message.update)
	}
	if !message.late {
		if err := r.runLateSignals(); err != nil {
			return err
		}
		if err := r.runSignalHandler(message); err != nil || message.handled && !message.kept {
			return err
		}
	}
	r.arrived = append(r.arrived, message)
	return nil
}

// runUpdate runs an update's handler. On replay, that's for what it does to
// the workflow's state, and the caller keeps the recorded answer. An update
// without an answer gets one.
func (r *workflowReplay) runUpdate(update *workflowUpdate) error {
	_, registered := r.updateHandlers[update.Name]
	if update.answered && !update.ranHandler() {
		return nil
	}
	if !update.answered && !r.offline && !r.observing {
		answer, requests, decodeFault := r.answerUpdate(update, true)
		var unread *payloadReferenceReadError
		if decodeFault != nil && errors.As(decodeFault, &unread) {
			return decodeFault
		}
		if r.fault != nil {
			return r.fault
		}
		r.prefix = append(append(r.prefix, requests...), *answer)
		r.handlerCancelledScope = r.handlerCancelledScope || len(requests) != 0
		return nil
	}
	if !registered {
		if update.answered && update.failed == "" {
			return &updateHandlerUnavailable{name: update.Name, sequence: update.accepted}
		}
		return nil
	}
	_, _, decodeFault := r.answerUpdate(update, false)
	if r.fault != nil {
		return r.fault
	}
	if decodeFault != nil && update.answered && update.failed == "" {
		return decodeFault
	}
	return nil
}

// beginCondition gives the signals that arrived to the condition that the
// workflow has reached. No later AwaitSignal returns the ones with a handler.
func (r *workflowReplay) beginCondition() error {
	if err := r.runLateSignals(); err != nil {
		return err
	}
	r.arrived = slices.DeleteFunc(r.arrived, func(message *workflowMessage) bool { return message.handled })
	return nil
}

// takeSignal returns the earliest signal for name that arrived and that
// nothing took, or nil.
func (r *workflowReplay) takeSignal(name string) *signalReceipt {
	for index, message := range r.arrived {
		if message.signal.SignalName == name {
			r.arrived = append(r.arrived[:index:index], r.arrived[index+1:]...)
			return message.signal
		}
	}
	return nil
}

func (r *workflowReplay) peekSignal(name string) *signalReceipt {
	for _, message := range r.arrived {
		if message.signal.SignalName == name {
			return message.signal
		}
	}
	return nil
}

func (receipt *signalReceipt) read(ctx context.Context, reader replayPayloadReader) ([]avro.Value, error) {
	if receipt.arguments == nil {
		arguments, _, err := reader.signalArguments(ctx, receipt.Arguments)
		if err != nil {
			return nil, err
		}
		receipt.arguments = &arguments
	}
	return *receipt.arguments, nil
}

// decodeSignal decodes a signal's input into the destination of the wait
// that takes it.
func (r *workflowReplay) decodeSignal(receipt *signalReceipt, destination any) error {
	arguments, err := receipt.read(r.taskContext, r.reader)
	if _, unit := destination.(*dw.Unit); unit && err == nil && len(arguments) == 0 {
		return nil
	}
	if err == nil && len(arguments) != 1 {
		err = errors.New("Go signals require exactly one input argument")
	}
	if err == nil {
		err = arguments[0].Decode(destination)
	}
	if err != nil {
		r.fault = &workflowHistoryDecodeError{
			event: "SignalReceived", sequence: receipt.sequence, reason: "payload_type_mismatch",
			value: signalValue(receipt.SignalName, destination), cause: err,
		}
		return r.fault
	}
	return nil
}

// runSignalHandler runs the signal's handler, if the workflow has one.
func (r *workflowReplay) runSignalHandler(message *workflowMessage) error {
	handler, registered := r.signalHandlers[message.signal.SignalName]
	if !registered {
		return nil
	}
	message.handled = true
	live := !r.offline && r.taskID != "" && message.taskID == r.taskID
	arguments, err := message.signal.read(r.taskContext, r.reader)
	var frame []byte
	if err == nil {
		frame, err = positionalArgumentFrame(arguments, handler.unitInput)
	}
	if err == nil {
		err = r.executeSignalHandler(handler, workflowcontext.ReadOnlyContext(r.operationContext), frame, live)
		if err == nil {
			return nil
		}
		var inputError *handlerInputError
		if !errors.As(err, &inputError) {
			return &signalHandlerFault{sequence: message.signal.sequence, cause: err}
		}
	}
	return &workflowHistoryDecodeError{
		event: "SignalReceived", sequence: message.signal.sequence, reason: "payload_type_mismatch",
		value: fmt.Sprintf("signal %q", message.signal.SignalName), cause: err,
	}
}
