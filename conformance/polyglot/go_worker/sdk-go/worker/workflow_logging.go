package worker

import (
	"context"
	"log/slog"
	"sync/atomic"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// The gate stays with derived loggers as replay moves into live execution.
type workflowLogGate struct {
	task context.Context
	live atomic.Bool
}

func (gate *workflowLogGate) logger(handler slog.Handler) *slog.Logger {
	return slog.New(workflowLogHandler{Handler: handler, gate: gate})
}

type workflowLogHandler struct {
	slog.Handler
	gate *workflowLogGate
}

func (h workflowLogHandler) canWrite() bool {
	return h.gate.live.Load() && h.gate.task.Err() == nil
}

func (h workflowLogHandler) Enabled(ctx context.Context, level slog.Level) bool {
	return h.canWrite() && h.Handler.Enabled(ctx, level)
}

func (h workflowLogHandler) Handle(ctx context.Context, record slog.Record) error {
	if h.canWrite() {
		return h.Handler.Handle(ctx, record)
	}
	return nil
}

func (h workflowLogHandler) WithAttrs(attrs []slog.Attr) slog.Handler {
	h.Handler = h.Handler.WithAttrs(attrs)
	return h
}

func (h workflowLogHandler) WithGroup(name string) slog.Handler {
	h.Handler = h.Handler.WithGroup(name)
	return h
}

// advanceReplayCursor leaves a step that ends in the turn that records it.
func (r *workflowReplay) advanceReplayCursor() {
	r.cursor++
	r.skipHandlerRequests()
	r.refreshWorkflowLogging()
	// An error ends the workflow's next operation.
	_ = r.runMessages(0, 0)
}

func (r *workflowReplay) refreshWorkflowLogging() {
	if r.logGate != nil {
		r.logGate.live.Store(r.cursor == len(r.steps))
	}
}

func (r *workflowReplay) stopWorkflowLogging() {
	if r.logGate != nil {
		r.logGate.live.Store(false)
	}
}

func (r *workflowReplay) handlerContext(view workflowcontext.ReadOnlyContext, live bool) (workflowcontext.Context, func()) {
	ctx := workflowcontext.WithIdentity(workflowcontext.HandlerContext(view), r.identity)
	if !live || r.logHandler == nil {
		return ctx, func() {}
	}
	gate := &workflowLogGate{task: r.logGate.task}
	gate.live.Store(true)
	return workflowcontext.WithLogger(ctx, gate.logger(r.logHandler)), func() { gate.live.Store(false) }
}
