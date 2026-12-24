package worker

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

type workflowTaskTurn struct {
	Sequence     int  `json:"turn_sequence"`
	HistoryStart int  `json:"history_start_sequence"`
	HistoryEnd   *int `json:"history_end_sequence"`
}

func (turn *workflowTaskTurn) UnmarshalJSON(data []byte) error {
	var fields struct {
		Sequence     int             `json:"turn_sequence"`
		HistoryStart *int            `json:"history_start_sequence"`
		HistoryEnd   json.RawMessage `json:"history_end_sequence"`
	}
	if err := json.Unmarshal(data, &fields); err != nil {
		return err
	}
	if fields.Sequence < 1 || fields.HistoryStart == nil || len(fields.HistoryEnd) == 0 {
		return errors.New("workflow turn is missing its ordinal or history cut")
	}
	var end *int
	if err := json.Unmarshal(fields.HistoryEnd, &end); err != nil {
		return err
	}
	*turn = workflowTaskTurn{Sequence: fields.Sequence, HistoryStart: *fields.HistoryStart, HistoryEnd: end}
	return nil
}

type stagedPatchState uint8

const (
	stagedPatchUnready stagedPatchState = iota
	stagedPatchInactive
	stagedPatchActive
)

const legacyPatchVersion = -1
const activePatchVersion = 1
const unsupportedStagedPatchReason = "unsupported_workflow_patch"

type unsupportedStagedPatch struct {
	changeID string
	version  int
}

func (*unsupportedStagedPatch) Error() string {
	return "recorded staged workflow patch is unavailable"
}

type stagedPatchClaim struct {
	TurnSequence int               `json:"turn_sequence"`
	States       map[string]string `json:"states"`
}

func validStagedPatchID(id string) bool {
	return id != "" && utf8.ValidString(id) && strings.Trim(id, " \t\n\r\v\x00") == id
}

func (r *Registration) checkRecordedStagedPatches(events []historyEvent) error {
	for index, event := range events {
		if event.Kind != "VersionMarkerRecorded" || event.Sequence != index+1 || event.Recorded.IsZero() {
			continue
		}
		var marker struct {
			workflowPatchMarker
			Staged bool `json:"staged_workflow_patch"`
		}
		if json.Unmarshal(event.Payload, &marker) != nil || !marker.Staged || !validStagedPatchID(marker.ChangeID) ||
			marker.MinSupported != legacyPatchVersion || marker.MaxSupported != activePatchVersion ||
			(marker.Version != legacyPatchVersion && marker.Version != activePatchVersion) {
			continue
		}
		if _, supported := r.patchIDs[marker.ChangeID]; !supported {
			return &unsupportedStagedPatch{changeID: marker.ChangeID, version: marker.Version}
		}
	}
	return nil
}

// claimedPatchStates reads the Server's decisions about the staged patches
// that this worker supports.
func (r *Registration) claimedPatchStates(claim *workflowClaim) (map[string]stagedPatchState, error) {
	if claim.PatchState == nil && (claim.Turn == nil || !r.stagedPatches) {
		return nil, nil
	}
	if !r.stagedPatches || claim.Turn == nil || claim.PatchState == nil || claim.PatchState.States == nil ||
		claim.PatchState.TurnSequence != claim.Turn.Sequence {
		return nil, errors.New("workflow claim has no valid negotiated staged patch state")
	}
	states := make(map[string]stagedPatchState, len(claim.PatchState.States))
	for id, recorded := range claim.PatchState.States {
		if !validStagedPatchID(id) {
			return nil, errors.New("workflow claim has an invalid staged patch ID")
		}
		switch recorded {
		case "unready":
			continue
		case "inactive":
			states[id] = stagedPatchInactive
		case "active":
			states[id] = stagedPatchActive
		default:
			return nil, errors.New("workflow claim has an invalid staged patch decision")
		}
		if _, supported := r.patchIDs[id]; !supported {
			return nil, errors.New("workflow claim reports readiness for an undeclared patch")
		}
	}
	return states, nil
}

type workflowPatchMarker struct {
	ChangeID     string `json:"change_id,omitempty"`
	Version      int    `json:"version,omitempty"`
	MinSupported int    `json:"min_supported,omitempty"`
	MaxSupported int    `json:"max_supported,omitempty"`
}

func recordedPatchMarker(event historyEvent, marker *workflowPatchMarker) (replayStep, error) {
	if marker == nil || marker.ChangeID == "" || event.Recorded.IsZero() {
		return replayStep{}, errors.New("invalid staged workflow patch history")
	}
	return replayStep{resolved: event.Recorded, patch: marker, historySeq: event.Sequence}, nil
}

// patchState returns the state of a change ID at the replay's position. The
// Server decides about an ID that the worker lists in SupportedPatchIDs. Any
// other ID takes the patched branch once the workflow runs past its history,
// as workflow.GetVersion takes its maximum there.
func (r *workflowReplay) patchState(changeID string) stagedPatchState {
	if _, staged := r.stagedPatchIDs[changeID]; staged {
		return r.patchStates[changeID]
	}
	if r.cursor < len(r.steps) || r.offline {
		return stagedPatchUnready
	}
	return stagedPatchActive
}

// stagedPatch makes a decision in the logical turn selected by the caller.
// A committed turn can have more code after its final recorded command.
func (r *workflowReplay) stagedPatch(changeID string, turn workflowTaskTurn, state stagedPatchState, source workflowcontext.Source) (bool, error) {
	if err := r.canRun(); err != nil {
		return false, err
	}
	if !validStagedPatchID(changeID) {
		r.fault = errors.New("a staged workflow patch requires a nonempty change ID without surrounding whitespace or NUL characters")
		return false, r.fault
	}
	if active, known := r.patchDecisions[changeID]; known {
		return active, nil
	}
	if _, ranged := r.versionDecisions[changeID]; ranged {
		r.fault = fmt.Errorf("change ID %q has a ranged version, so Patched can't select it", changeID)
		return false, r.fault
	}
	if r.cursor < len(r.steps) {
		step := r.steps[r.cursor]
		marker := step.patch
		if marker != nil && marker.ChangeID == changeID &&
			(turn.HistoryEnd == nil || step.historySeq <= *turn.HistoryEnd) {
			return r.applyRecordedPatch(marker, source)
		}
	}
	if turn.HistoryEnd != nil || state == stagedPatchUnready {
		return r.rememberPatch(changeID, false), nil
	}
	version := legacyPatchVersion
	if state == stagedPatchActive {
		version = activePatchVersion
	}
	marker := workflowPatchMarker{
		ChangeID: changeID, Version: version, MinSupported: legacyPatchVersion, MaxSupported: activePatchVersion,
	}
	r.prefix = append(r.prefix, workflowCommand{
		Type: "record_version_marker", workflowPatchMarker: marker,
	})
	return r.rememberPatch(changeID, version == activePatchVersion), nil
}

func (r *workflowReplay) rememberPatch(changeID string, active bool) bool {
	if r.patchDecisions == nil {
		r.patchDecisions = make(map[string]bool)
	}
	r.patchDecisions[changeID] = active
	return active
}

func (r *workflowReplay) applyRecordedPatch(marker *workflowPatchMarker, source workflowcontext.Source) (bool, error) {
	if marker.MinSupported != legacyPatchVersion || marker.MaxSupported != activePatchVersion ||
		(marker.Version != legacyPatchVersion && marker.Version != activePatchVersion) {
		r.fault = shapeMismatch(r.cursor+1, "stageable patch", "recorded patch",
			"version_marker_incompatible_range", "recorded patch does not support the staged version range", source)
		return false, r.fault
	}
	r.advanceReplayCursor()
	return r.rememberPatch(marker.ChangeID, marker.Version == activePatchVersion), nil
}
