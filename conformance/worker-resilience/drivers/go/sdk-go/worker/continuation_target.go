package worker

import (
	"context"
	"errors"
	"net/http"

	"go.durable-workflow.com/sdk/internal/transport"
)

const (
	targetBuildCapability    = "continue_as_new_target_build"
	targetBuildProtocol      = "1.21"
	promotedBuildUnavailable = "promoted_build_unavailable"
)

// targetBuildCommand reports whether commands continue the run with a
// target build, and whether that target is the promoted build.
func targetBuildCommand(commands []workflowCommand) (targeted, promoted bool) {
	for _, command := range commands {
		if command.Type == "continue_as_new" && command.TargetBuild != "" {
			return true, command.TargetBuild == "promoted"
		}
	}
	return false, false
}

// releasePromotedContinuation reports a completion that Native refused
// because the task queue has no promoted build. Native records the refusal
// and makes the workflow task available again later. It returns false for
// any other completion error.
func (r *Registration) releasePromotedContinuation(ctx context.Context, path string, claim *workflowClaim, commands []workflowCommand, err error) (bool, error) {
	var refusal *transport.Error
	if _, promoted := targetBuildCommand(commands); !promoted || !errors.As(err, &refusal) ||
		refusal.StatusCode != http.StatusConflict || refusal.Code != promotedBuildUnavailable {
		return false, nil
	}
	request := struct {
		workflowFence
		Failure workflowTaskFailure `json:"failure"`
	}{
		workflowFence: claim.workflowFence,
		Failure: workflowTaskFailure{
			Type: "PromotedBuildUnavailable", Message: "The promoted build is unavailable for the successor workflow.",
			Reason: promotedBuildUnavailable,
		},
	}
	r.logger.InfoContext(ctx, "Go workflow task will retry after the Server refused the promoted build",
		"worker_id", r.workerID, "workflow_task_id", claim.TaskID, "workflow_run_id", claim.RunID)
	var receipt struct{}
	return true, r.http.Request(ctx, "fail workflow task", http.MethodPost, path+"/fail", protocolHeader,
		workflowTurnsProtocol, request, &receipt)
}
