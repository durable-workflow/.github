package worker

import (
	"context"
	"encoding/json"
	"slices"
	"time"

	"go.durable-workflow.com/sdk/tracecontext"
)

// WorkflowTrace contains trace metadata attached to one live workflow claim.
// TraceParent is the run origin. CommandTraceParent links the signal, update,
// or pending cancellation when the Server supplies a link for this claim.
//
// Experimental: see Config.StartWorkflowTrace.
type WorkflowTrace struct {
	Namespace          string
	TaskID             string
	RunID              string
	WorkflowType       string
	TraceParent        string
	CommandID          string
	CommandTraceParent string
}

func (r *Registration) traceClaim(ctx context.Context, claim *workflowClaim) (context.Context, func()) {
	if r.workflowTrace == nil || ctx.Err() != nil {
		return ctx, nil
	}
	trace := WorkflowTrace{
		Namespace: r.http.Namespace(), TaskID: claim.TaskID, RunID: claim.RunID, WorkflowType: claim.Type,
		TraceParent: r.traceCapability.Origin(claim.TraceOrigin),
	}
	var commands [2]string
	if slices.Contains(r.traceCapability.Operations, "cancel") {
		commands[0] = pendingCancellationRequestID(claim.Cancellation)
	}
	if claim.ResumeKind == "workflow_signal" || claim.ResumeKind == "workflow_update" {
		commands[1] = claim.Command
	}
	for _, id := range commands {
		if parent := r.traceCapability.CommandParent(claim.TraceLinks, trace.Namespace, trace.RunID, trace.TaskID, id); parent != "" {
			trace.CommandID, trace.CommandTraceParent = id, parent
			break
		}
	}
	if trace.TraceParent == "" && trace.CommandTraceParent == "" {
		return ctx, nil
	}
	if trace.TraceParent != "" {
		claim.traceParent = trace.TraceParent
		ctx = tracecontext.WithTraceParent(ctx, trace.TraceParent)
	}
	return ctx, startWorkflowTrace(ctx, r.workflowTrace, trace)
}

func pendingCancellationRequestID(raw json.RawMessage) string {
	var pending struct {
		ID          string     `json:"request_id"`
		DeliveredAt *time.Time `json:"delivered_at"`
	}
	if json.Unmarshal(raw, &pending) != nil || pending.DeliveredAt != nil {
		return ""
	}
	return pending.ID
}

func startWorkflowTrace(ctx context.Context, callback func(context.Context, WorkflowTrace) func(), trace WorkflowTrace) (end func()) {
	defer func() { _ = recover() }()
	return callback(ctx, trace)
}

func endWorkflowTrace(callback func()) {
	defer func() { _ = recover() }()
	callback()
}
