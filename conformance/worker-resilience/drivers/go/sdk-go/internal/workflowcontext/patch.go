package workflowcontext

import "errors"

// WithPatchRuntime binds version marker decisions to the replay engine.
func WithPatchRuntime(ctx Context, patch func(string, Source) (bool, error)) Context {
	ctx.patch = patch
	return ctx
}

// PatchDecision evaluates the recorded version marker at the current turn.
func PatchDecision(ctx Context, id string, source Source) (bool, error) {
	if ctx.patch == nil {
		return false, errors.New("workflow patch decisions require a tracked replay")
	}
	ctx.observe()
	return ctx.patch(id, source)
}
