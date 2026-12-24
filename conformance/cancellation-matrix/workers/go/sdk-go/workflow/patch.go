package workflow

import "go.durable-workflow.com/sdk/internal/workflowcontext"

// Patched reports whether the run takes the changed code. It returns true
// for a run that reaches this place for the first time, and records a version
// marker, so that replays decide the same way. It returns false for a run that
// had already passed this place when Patched was added:
//
//	if workflow.Patched(ctx, "pause-before-approval") {
//		// the new code
//	}
//
// The workflow keeps its first decision every time it reaches the same ID.
// For an ID in the worker's SupportedPatchIDs, a staged change, Patched
// returns false until the Server activates the change.
func Patched(ctx Context, changeID string) bool {
	defer workflowcontext.Pause(ctx.state())()
	patched, _ := workflowcontext.PatchDecision(ctx.state(), changeID, workflowcontext.Caller())
	return patched
}

// DeprecatePatch preserves the version marker at a patch site after the
// workflow no longer needs the legacy branch. Keep the call at the position
// of the original Patched call until histories containing that marker retire.
func DeprecatePatch(ctx Context, changeID string) {
	defer workflowcontext.Pause(ctx.state())()
	_, _ = workflowcontext.PatchDecision(ctx.state(), changeID, workflowcontext.Caller())
}
