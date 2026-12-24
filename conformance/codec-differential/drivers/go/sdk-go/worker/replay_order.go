package worker

import (
	"encoding/json"
	"slices"
)

// Delete this file with old_server.go.

// replayOrder is the order in which replay reads a run's events. It is the
// recorded one, except where a cancellation scope was recorded before the
// signal that led to it.
//
// A Server before 3.77.0 records a scope when the worker opens it, and the
// signal of the task only when the task ends. Server 3.77.0 records the signal
// when it hands out the task.
//
//	SignalWaitOpened#1, SignalReceived, CancellationScopeOpened#2, SignalApplied#1
type replayOrder struct {
	history []historyEvent
	indexes []int
}

func newReplayOrder(history []historyEvent, start int) *replayOrder {
	order := &replayOrder{history: history}
	for index := start; index < len(history); index++ {
		order.indexes = append(order.indexes, index)
	}
	return order
}

func (order *replayOrder) more() bool { return len(order.indexes) != 0 }

func (order *replayOrder) next() int {
	index := order.indexes[0]
	order.indexes = order.indexes[1:]
	return index
}

// signalFirst puts the signal that had arrived before the scope at index, and
// the race that it decided, ahead of the scope. It reports whether there is one.
func (order *replayOrder) signalFirst(index int, steps []replayStep) bool {
	from := slices.IndexFunc(order.indexes, func(at int) bool { return order.history[at].Kind == "SignalApplied" })
	if from < 0 || !signalReceived(order.history[:index], order.history[order.indexes[from]]) {
		return false
	}
	// A signal that names a wait which isn't open yet came after the scope.
	var applied signalPayload
	if json.Unmarshal(order.history[order.indexes[from]].Payload, &applied) != nil || applied.WaitID != "" && signalWait(steps, applied.WaitID) == nil {
		return false
	}
	to := from + 1
	if to < len(order.indexes) && order.history[order.indexes[to]].Kind == "SelectionResolved" {
		to++
	}
	moved := append(slices.Clone(order.indexes[from:to]), index)
	moved = append(moved, order.indexes[:from]...)
	order.indexes = append(moved, order.indexes[to:]...)
	return true
}

func signalReceived(history []historyEvent, applied historyEvent) bool {
	id := func(event historyEvent) string {
		var payload signalPayload
		if json.Unmarshal(event.Payload, &payload) != nil {
			return ""
		}
		return payload.SignalID
	}
	signal := id(applied)
	return signal != "" && slices.ContainsFunc(history, func(event historyEvent) bool {
		return event.Kind == "SignalReceived" && id(event) == signal
	})
}

// awaitsSignal reports whether the workflow's last step waits for a signal.
func awaitsSignal(steps []replayStep) bool {
	at := lastOperation(steps)
	if at == 0 || acceptsNextSchedule(steps, parallelBarrierMember{}) {
		return false
	}
	return steps[at-1].cancellation == nil && (steps[at-1].signal != nil || steps[at-1].selectionHistory != nil)
}
