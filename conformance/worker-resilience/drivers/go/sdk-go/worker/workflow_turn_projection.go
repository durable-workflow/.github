package worker

import (
	"encoding/json"
	"errors"
	"slices"
	"strings"
)

const sdkBehaviorFlagActivation = "SdkBehaviorFlagsActivated"

type workflowTaskTurnInput struct {
	HistorySequence int `json:"history_sequence"`
	TurnSequence    int `json:"turn_sequence"`
}

type workflowTurnProjection struct {
	Turns  []workflowTaskTurn      `json:"workflow_task_turns"`
	Inputs []workflowTaskTurnInput `json:"workflow_task_turn_inputs"`
}

// liveBehaviorFlags validates the complete turn and application streams
// before the worker uses flag evidence or invokes any workflow handler.
func (projection workflowTurnProjection) liveBehaviorFlags(history []historyEvent, current *workflowTaskTurn, effective []string) (*replayBehaviorFlags, error) {
	if current == nil {
		if len(effective) != 0 {
			return nil, errors.New("effective SDK behavior flags require a live workflow turn")
		}
		for _, event := range history {
			if event.Kind == sdkBehaviorFlagActivation {
				return nil, errors.New("SDK behavior flag history requires a live workflow turn")
			}
		}
		return nil, nil
	}
	if current.Sequence < 1 || len(projection.Turns) != current.Sequence || current.HistoryEnd != nil {
		return nil, errors.New("workflow history does not reach its live turn")
	}
	tail := projection.Turns[len(projection.Turns)-1]
	if tail.Sequence != current.Sequence || tail.HistoryStart != current.HistoryStart || tail.HistoryEnd != nil {
		return nil, errors.New("workflow history does not match its live turn")
	}
	if err := projection.check(); err != nil {
		return nil, err
	}
	flags, err := projection.behaviorFlagHistory(history, *current)
	if err != nil {
		return nil, err
	}
	wanted := make(map[string]struct{})
	for _, activation := range flags.activations {
		wanted[activation.id] = struct{}{}
	}
	for _, id := range effective {
		if _, valid := wanted[id]; !valid {
			return nil, errors.New("effective SDK behavior flags do not match the live turn")
		}
		delete(wanted, id)
	}
	if len(wanted) != 0 {
		return nil, errors.New("effective SDK behavior flags do not match the live turn")
	}
	return flags, nil
}

func (projection workflowTurnProjection) snapshotBehaviorFlags(history []historyEvent, allowOpenTurn bool) (*replayBehaviorFlags, error) {
	if !slices.ContainsFunc(history, func(event historyEvent) bool { return event.Kind == sdkBehaviorFlagActivation }) {
		return nil, nil
	}
	if len(projection.Turns) == 0 {
		return nil, errors.New("SDK behavior flag history requires recorded workflow turns")
	}
	tail := projection.Turns[len(projection.Turns)-1]
	if tail.HistoryEnd == nil && !allowOpenTurn {
		return nil, errors.New("completed SDK behavior flag history requires a closed final turn")
	}
	if err := projection.check(); err != nil {
		return nil, err
	}
	return projection.behaviorFlagHistory(history, tail)
}

func (projection workflowTurnProjection) behaviorFlagHistory(history []historyEvent, target workflowTaskTurn) (*replayBehaviorFlags, error) {
	flags := &replayBehaviorFlags{turn: target}
	seen := make(map[string]struct{})
	for _, event := range history {
		if event.Kind != sdkBehaviorFlagActivation {
			continue
		}
		var activation struct {
			Version int      `json:"schema_version"`
			Turn    int      `json:"turn_sequence"`
			Cut     int      `json:"effective_history_sequence"`
			Added   []string `json:"added_sdk_behavior_flags"`
		}
		if err := json.Unmarshal(event.Payload, &activation); err != nil || activation.Version != 1 ||
			activation.Turn < 1 || activation.Turn > target.Sequence || activation.Cut != event.Sequence || len(activation.Added) == 0 {
			return nil, errors.New("invalid SDK behavior flag activation record")
		}
		emitter := projection.Turns[activation.Turn-1]
		if emitter.HistoryEnd == nil || activation.Cut <= emitter.HistoryStart || activation.Cut > *emitter.HistoryEnd {
			return nil, errors.New("SDK behavior flag activation is outside its emitting turn")
		}
		for _, id := range activation.Added {
			if _, duplicate := seen[id]; duplicate || id == "" || strings.TrimSpace(id) != id {
				return nil, errors.New("invalid or repeated SDK behavior flag activation")
			}
			seen[id] = struct{}{}
			flags.activations = append(flags.activations, behaviorFlagActivation{
				id: id, emittingTurn: activation.Turn, effectiveHistoryFrom: activation.Cut,
			})
		}
	}
	return flags, nil
}

// check refuses turns that aren't in order, or that lie open before the last.
func (projection workflowTurnProjection) check() error {
	previousEnd := 0
	for index, turn := range projection.Turns {
		if turn.Sequence != index+1 || turn.HistoryStart < previousEnd ||
			turn.HistoryEnd == nil && index != len(projection.Turns)-1 || turn.HistoryEnd != nil && *turn.HistoryEnd < turn.HistoryStart {
			return errors.New("invalid logical workflow turns")
		}
		if turn.HistoryEnd != nil {
			previousEnd = *turn.HistoryEnd
		}
	}
	return nil
}
