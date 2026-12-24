package worker

import "fmt"

// maxStepsAfterDelivery bounds the steps in a cancelled scope that one task
// ends without any other progress. Each ends at once, so a workflow that
// repeats one in a loop would never give its task back.
const maxStepsAfterDelivery = 1000

// stepAfterDelivery ends a step that joins a scope after the workflow received
// the scope's cancellation (.github#916). The Server admits no step there, so
// the step returns the same cancellation and nothing is sent. A step that
// history records, for example one in a shielded scope, replays as recorded.
func (r *workflowReplay) stepAfterDelivery(scope string) error {
	if scope == rootScope {
		return nil
	}
	cancelled := r.scopes.delivered(scope, r.cursor)
	if cancelled == nil {
		return nil
	}
	if r.cursor < len(r.steps) {
		step := r.steps[r.cursor]
		if step.scopeStep == nil && step.memberScope() == scope ||
			step.scopeStep != nil && !step.scopeStep.request && step.scopeStep.scope != nil && step.scopeStep.scope.parent == scope {
			return nil
		}
	}
	if r.cursor != r.cancelledStepsAt {
		r.cancelledSteps, r.cancelledStepsAt = 0, r.cursor
	}
	if r.cancelledSteps++; r.cancelledSteps > maxStepsAfterDelivery {
		r.fault = fmt.Errorf("workflow tried more than %d steps in the cancelled scope %s: return from the scope's body when a "+
			"step returns its cancellation, and run cleanup after the scope or in a scope with Shielded set",
			maxStepsAfterDelivery, cancelled.id)
		return r.fault
	}
	cause := cancelled.request.cause
	return &cause
}

// refuseStep handles a step that this worker can't run, for example a
// cancellation scope with a Server that doesn't support them. It isn't a
// failure of the step, so the workflow's code must not handle it: a saga would
// compensate although nothing failed (.github#917). The task fails, and a
// worker that can run the step goes on with the run.
func (r *workflowReplay) refuseStep(reason, message string) error {
	if r.observing {
		// A query sees the state that the failed task leaves behind.
		return r.yield(nil)
	}
	r.fault = scopeRefusal(reason, message)
	return r.fault
}
