package workflow

import "go.durable-workflow.com/sdk/internal/workflowcontext"

// DefaultVersion is the version GetVersion returns where the run reached a
// change point before the code recorded a marker for it.
const DefaultVersion = -1

// GetVersion returns the version of the change point changeID that this run
// uses, between minSupported and maxSupported. A run that reaches the change
// point for the first time records maxSupported in a version marker and keeps
// it. Replay returns the recorded version. Where the history shows the run
// passed the point before the marker existed, GetVersion returns
// DefaultVersion. Each later call with the same ID returns the first
// decision.
//
// Raise maxSupported when you add a branch, and raise minSupported once no
// open run still needs the old one. Keep minSupported at DefaultVersion while
// runs recorded before the first marker are still open.
// sdk.WorkflowVersionUsage reports which open runs still recorded an older
// version.
//
// The marker is recorded with a record_version_marker command in the
// workflow task's completion, and the Server records VersionMarkerRecorded.
// Replay fails the workflow task with reason
// "version_marker_incompatible_range" when the recorded version, or
// DefaultVersion, lies outside the range; "version_change_id_mismatch" when
// the marker at this point names another change ID; "version_change_id_invalid"
// for an empty or padded change ID; and "version_range_invalid" when
// minSupported exceeds maxSupported or either is outside 32-bit integers.
// Each of these blocks replay until the run is repaired, and GetVersion
// returns the failure.
//
// GetVersion shares Patched's replay rules: a marker recorded at this
// position decides, and a committed workflow turn without a marker takes
// DefaultVersion. A change ID belongs to either Patched or GetVersion, not
// both.
func GetVersion(ctx Context, changeID string, minSupported, maxSupported int) (int, error) {
	defer workflowcontext.Pause(ctx.state())()
	return workflowcontext.GetVersion(ctx.state(), changeID, minSupported, maxSupported, workflowcontext.Caller())
}
