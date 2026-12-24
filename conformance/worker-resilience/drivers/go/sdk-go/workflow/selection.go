package workflow

import (
	"errors"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// ErrSelectionLost is returned by Get on a future that lost a Select.
//
// Experimental: a later v1 release may let Get wait for the outcome of an
// operation that lost a selection and was not cancelled.
var ErrSelectionLost = errors.New("workflow future lost its selection")

// Selection is the recorded winner of a Select call.
type Selection struct {
	index  int
	cancel func(workflowcontext.Source) error
}

// Index is the position of the winning future in the Select call.
func (selection Selection) Index() int {
	return selection.index
}

// CancelLosers asks the Server to cancel the losing operations that are
// still open. Repeating the call has no effect. A loser that already
// settled keeps its outcome. The Server cancels only activity and timer
// losers: when the loser is a child, a child group, a signal or a
// condition, CancelLosers returns an error.
func (selection Selection) CancelLosers() error {
	if selection.cancel == nil {
		return errors.New("workflow selection did not reach a recorded winner")
	}
	return selection.cancel(workflowcontext.Caller())
}

// Select starts the futures together and waits for the Server to record
// the first one to finish. Read the winner's result or failure with its
// Get method. Get on a losing future returns ErrSelectionLost. An activity
// retry keeps the selection open, and replay consumes the same recorded
// winner. Return a suspension error promptly so the worker can join the
// workflow coroutine at the task boundary.
//
// Select takes two futures, in either order, from these pairs:
//
//   - an activity and a timer;
//   - a child workflow and a signal;
//   - two signals with different names;
//   - a child workflow or a child group and a condition;
//   - a child group and a signal;
//   - a child workflow or a child group and a timer;
//   - a timer and a condition.
//
// Other combinations return an error before any operation starts. Later releases accept more members
// without changing this signature.
//
// PrepareCondition makes a condition member and PrepareChildGroup a child
// group member. A condition wins when a signal or update handler makes its predicate
// true, and Get returns true. When its timeout expires first it wins with
// false. A child group wins when its last child completes,
// or at its first child failure.
//
// If a member is already decided when Select runs, because its signal has
// arrived or its predicate is true, it wins at once, the first one in the
// list. Select then starts nothing, and CancelLosers has nothing to cancel. So
// when the signal has already arrived, the child workflow doesn't start. If it
// has to run in any case, call it after Select with [CallChildWorkflow].
//
// A losing child, or each child of a losing group, keeps running under its
// parent-close policy. A timer that loses to a child, a group or a
// condition keeps running until CancelLosers cancels it. A losing signal
// wait stays open: the next AwaitSignal of that name receives the next
// input of that signal. A losing condition is not evaluated again; signals
// that arrive later still run their handlers.
//
// When the run is cancelled while the selection waits, the Server cancels both
// members and Select returns the *CancellationError. A selection that resolved
// before the request returns its winner, and the cancellation reaches the next
// wait.
//
// An update that arrives while the selection waits runs at the selection,
// before Select returns. It can make a condition member true.
func Select(ctx Context, futures ...Awaitable) (Selection, error) {
	defer workflowcontext.Pause(ctx.state())()
	if len(futures) != 2 || futures[0] == nil || futures[1] == nil || !selectablePair(futures[0].prepared(), futures[1].prepared()) {
		return Selection{}, errors.New("workflow selection takes an activity and a timer, a child workflow and a signal, two signals with different names, " +
			"a child workflow or child group and a condition, a child group and a signal, a child workflow or child group and a timer, or a timer and a condition")
	}
	for i, future := range futures {
		if err := future.claimSelection(); err != nil {
			for _, claimed := range futures[:i] {
				claimed.release()
			}
			return Selection{}, err
		}
	}
	members := make([]workflowcontext.SelectMember, len(futures))
	for i, future := range futures {
		members[i] = selectMember(future.prepared(), future.destination())
	}
	outcome, err := workflowcontext.Select(ctx.state(), members, workflowcontext.Caller())
	if err != nil {
		for _, future := range futures {
			future.release()
		}
		return Selection{}, err
	}
	for i, future := range futures {
		var failure error
		if i == outcome.Winner {
			failure = outcome.Failure
			if futures[i].prepared().kind == conditionOperation {
				*future.destination().(*bool) = outcome.Satisfied
			}
		}
		future.settle(i == outcome.Winner, failure)
	}
	return Selection{index: outcome.Winner, cancel: outcome.Cancel}, nil
}

func selectMember(operation preparedOperation, destination any) workflowcontext.SelectMember {
	member := workflowcontext.SelectMember{
		Kind: operation.kind.String(), Name: operation.name, Arguments: operation.arguments,
		Activity: operation.options, Child: operation.child, Delay: operation.delay,
		Condition: operation.condition, Predicate: operation.predicate, Destination: destination,
	}
	for _, child := range operation.children {
		member.Group = append(member.Group, selectMember(child.prepared(), child.destination()))
	}
	return member
}

func selectablePair(first, second preparedOperation) bool {
	pair := [2]operationKind{first.kind, second.kind}
	switch pair {
	case [2]operationKind{activityOperation, timerOperation}, [2]operationKind{timerOperation, activityOperation},
		[2]operationKind{childOperation, signalOperation}, [2]operationKind{signalOperation, childOperation},
		[2]operationKind{childOperation, conditionOperation}, [2]operationKind{conditionOperation, childOperation},
		[2]operationKind{groupOperation, conditionOperation}, [2]operationKind{conditionOperation, groupOperation},
		[2]operationKind{childOperation, timerOperation}, [2]operationKind{timerOperation, childOperation},
		[2]operationKind{groupOperation, timerOperation}, [2]operationKind{timerOperation, groupOperation},
		[2]operationKind{timerOperation, conditionOperation}, [2]operationKind{conditionOperation, timerOperation}:
		return true
	case [2]operationKind{groupOperation, signalOperation}, [2]operationKind{signalOperation, groupOperation}:
		// A signal's selection key is its name, and a group's is "group".
		return first.name != "group" && second.name != "group"
	case [2]operationKind{signalOperation, signalOperation}:
		return first.name != second.name
	}
	return false
}
