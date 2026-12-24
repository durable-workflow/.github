package worker

import (
	"encoding/json"
	"fmt"
	"math"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

func hasNumericVersionFields(payload json.RawMessage) bool {
	var fields struct {
		Version *int `json:"version"`
		Minimum *int `json:"min_supported"`
		Maximum *int `json:"max_supported"`
		Staged  bool `json:"staged_workflow_patch"`
	}
	return json.Unmarshal(payload, &fields) == nil && !fields.Staged &&
		fields.Version != nil && fields.Minimum != nil && fields.Maximum != nil
}

func (r *workflowReplay) readRecordedVersion(changeID string, source workflowcontext.Source) (int, error) {
	if err := r.canRun(); err != nil {
		return 0, err
	}
	retained, known := r.versionDecisions[changeID]
	if r.cursor == len(r.steps) || r.steps[r.cursor].patch == nil || r.steps[r.cursor].patch.ChangeID != changeID {
		if known {
			return retained, nil
		}
		if r.cursor < len(r.steps) {
			return 0, r.wrongCommand("numeric version marker "+changeID, r.steps[r.cursor].kind(), source)
		}
		r.fault = shapeMismatch(r.cursor+1, "numeric version marker "+changeID, "end of history",
			"recorded_command_mismatch", "workflow has no recorded numeric version marker", source)
		return 0, r.fault
	}
	step := r.steps[r.cursor]
	marker := step.patch
	if !step.numericVersion || marker.Version < marker.MinSupported || marker.Version > marker.MaxSupported ||
		(known && retained != marker.Version) {
		fault := shapeMismatch(r.cursor+1, "numeric version marker "+changeID, "recorded version marker",
			"version_marker_incompatible_range", "recorded numeric version has invalid bounds or differs from its first decision", source)
		fault.HistorySequence = step.openedAt
		r.fault = fault
		return 0, r.fault
	}
	if err := r.advance(step.resolved); err != nil {
		return 0, err
	}
	if r.versionDecisions == nil {
		r.versionDecisions = make(map[string]int)
	}
	r.versionDecisions[changeID] = marker.Version
	return marker.Version, nil
}

const versionMarkerCommand = "record_version_marker"

// MarshalJSON writes a version marker's version and range even when one of
// them is zero, which the embedded marker fields would omit. Other commands
// encode as their fields.
func (command workflowCommand) MarshalJSON() ([]byte, error) {
	type fields workflowCommand
	if command.Type != versionMarkerCommand {
		return json.Marshal(fields(command))
	}
	return json.Marshal(struct {
		fields
		Version      int `json:"version"`
		MinSupported int `json:"min_supported"`
		MaxSupported int `json:"max_supported"`
	}{fields(command), command.Version, command.MinSupported, command.MaxSupported})
}

// getVersion selects the version of a ranged change point. A marker recorded
// at the replay position decides it. Without one, a recorded command at that
// position, a committed turn, or an offline replay at the end of its history
// selects workflow.DefaultVersion, as Patched takes its legacy branch there. A new
// decision records maxSupported. Every decision must lie in the call's range.
func (r *workflowReplay) getVersion(changeID string, minSupported, maxSupported int, source workflowcontext.Source) (int, error) {
	if err := r.canRun(); err != nil {
		return 0, err
	}
	expected := "version marker " + changeID
	if !validStagedPatchID(changeID) {
		r.fault = shapeMismatch(r.cursor+1, "version marker", "version marker", "version_change_id_invalid",
			"a version marker requires a nonempty change ID without surrounding whitespace or NUL characters", source)
		return 0, r.fault
	}
	if minSupported > maxSupported || minSupported < math.MinInt32 || maxSupported > math.MaxInt32 {
		r.fault = shapeMismatch(r.cursor+1, expected, expected, "version_range_invalid",
			fmt.Sprintf("supported range %d..%d is empty or outside 32-bit integers", minSupported, maxSupported), source)
		return 0, r.fault
	}
	_, patched := r.patchDecisions[changeID]
	if _, staged := r.patchStates[changeID]; patched || staged {
		r.fault = fmt.Errorf("change ID %q is a staged patch, so GetVersion can't select it", changeID)
		return 0, r.fault
	}
	supported := func(version, sequence int) (int, error) {
		if version < minSupported || version > maxSupported {
			fault := shapeMismatch(r.cursor+1, expected, "recorded version marker", "version_marker_incompatible_range",
				fmt.Sprintf("version %d is outside the supported range %d..%d", version, minSupported, maxSupported), source)
			fault.HistorySequence = sequence
			r.fault = fault
			return 0, r.fault
		}
		if r.versionDecisions == nil {
			r.versionDecisions = make(map[string]int)
		}
		r.versionDecisions[changeID] = version
		return version, nil
	}
	turn := r.currentTurn()
	var marker *replayStep
	if r.cursor < len(r.steps) {
		step := &r.steps[r.cursor]
		if step.patch != nil && (turn.HistoryEnd == nil || step.historySeq <= *turn.HistoryEnd) {
			marker = step
		}
	}
	if decided, known := r.versionDecisions[changeID]; known {
		if marker != nil && marker.patch.ChangeID == changeID {
			// A writer that recorded the same decision again keeps it here.
			if marker.patch.Version != decided {
				fault := shapeMismatch(r.cursor+1, expected, "recorded version marker", "version_marker_incompatible_range",
					"the recorded version differs from the change ID's first decision", source)
				fault.HistorySequence = marker.openedAt
				r.fault = fault
				return 0, r.fault
			}
			r.advanceReplayCursor()
		}
		return supported(decided, 0)
	}
	if marker != nil {
		recorded := marker.patch
		if recorded.ChangeID != changeID {
			fault := shapeMismatch(r.cursor+1, expected, "version marker "+recorded.ChangeID, "version_change_id_mismatch",
				"workflow selected a different change ID than the recorded version marker", source)
			fault.HistorySequence = marker.openedAt
			r.fault = fault
			return 0, r.fault
		}
		if !marker.numericVersion || recorded.Version < recorded.MinSupported || recorded.Version > recorded.MaxSupported {
			fault := shapeMismatch(r.cursor+1, expected, "recorded version marker", "version_marker_incompatible_range",
				"the recorded marker is a staged patch or has an invalid range", source)
			fault.HistorySequence = marker.openedAt
			r.fault = fault
			return 0, r.fault
		}
		sequence := marker.openedAt
		r.advanceReplayCursor()
		return supported(recorded.Version, sequence)
	}
	if r.cursor < len(r.steps) || turn.HistoryEnd != nil || r.offline {
		// The run reached this point before the marker existed.
		return supported(legacyPatchVersion, 0)
	}
	r.prefix = append(r.prefix, workflowCommand{Type: versionMarkerCommand, source: source, workflowPatchMarker: workflowPatchMarker{
		ChangeID: changeID, Version: maxSupported, MinSupported: minSupported, MaxSupported: maxSupported,
	}})
	return supported(maxSupported, 0)
}
