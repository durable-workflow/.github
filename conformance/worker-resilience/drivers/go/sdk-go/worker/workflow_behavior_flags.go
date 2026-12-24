package worker

import (
	"errors"
	"fmt"
)

const timerCeilBehaviorFlag = "go.timer-ceil-v1"

// These are normalized replay inputs. The Server owns their wire projection.
type behaviorFlagActivation struct {
	id                   string
	emittingTurn         int
	effectiveHistoryFrom int
}

type replayBehaviorFlags struct {
	turn        workflowTaskTurn
	activations []behaviorFlagActivation
}

type unsupportedBehaviorFlag struct {
	id   string
	turn int
}

func (err *unsupportedBehaviorFlag) Error() string {
	return fmt.Sprintf("unsupported SDK behavior flag %q at logical turn %d", err.id, err.turn)
}

func (flags *replayBehaviorFlags) validate() error {
	if flags == nil || len(flags.activations) == 0 {
		return nil
	}
	turn := flags.turn
	if turn.Sequence < 1 || turn.HistoryStart < 0 ||
		(turn.HistoryEnd != nil && *turn.HistoryEnd < turn.HistoryStart) {
		return errors.New("flag-aware replay requires a valid logical history boundary")
	}
	seen := make(map[string]struct{}, len(flags.activations))
	var unsupported *unsupportedBehaviorFlag
	for _, activation := range flags.activations {
		_, duplicate := seen[activation.id]
		successor := turn.Sequence > activation.emittingTurn
		effective := turn.HistoryStart >= activation.effectiveHistoryFrom
		emitter := turn.Sequence == activation.emittingTurn
		if activation.id == "" || activation.emittingTurn < 1 || activation.effectiveHistoryFrom < 1 ||
			duplicate || effective != successor {
			return errors.New("SDK behavior flag history has an inconsistent activation boundary")
		}
		if emitter && (turn.HistoryEnd == nil || activation.effectiveHistoryFrom > *turn.HistoryEnd) {
			return errors.New("SDK behavior flag activation is outside its emitting turn")
		}
		seen[activation.id] = struct{}{}
		if effective && activation.id != timerCeilBehaviorFlag && unsupported == nil {
			unsupported = &unsupportedBehaviorFlag{id: activation.id, turn: turn.Sequence}
		}
	}
	if unsupported != nil {
		return unsupported
	}
	return nil
}

func (r *workflowReplay) hasBehaviorFlag(id string) bool {
	if r.behaviorFlags == nil || len(r.turns) == 0 {
		return false
	}
	turn := r.currentTurn()
	for _, activation := range r.behaviorFlags.activations {
		if activation.id == id && turn.Sequence > activation.emittingTurn && turn.HistoryStart >= activation.effectiveHistoryFrom {
			return true
		}
	}
	return false
}
