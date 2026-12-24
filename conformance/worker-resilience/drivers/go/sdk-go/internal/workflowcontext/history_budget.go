package workflowcontext

import "errors"

// HistoryBudget is a recorded history budget reading.
type HistoryBudget struct {
	EventCount         int64
	SizeBytes          int64
	FanOut             int64
	ContinueAsNew      bool
	Pressure           string
	PressureDimensions []string
}

// WithHistoryBudgetRuntime provides the replay-owned history budget reader.
func WithHistoryBudgetRuntime(ctx Context, read func(Source) (HistoryBudget, error)) Context {
	ctx.historyBudget = read
	return ctx
}

// ReadHistoryBudget records or replays one history budget reading.
func ReadHistoryBudget(ctx Context, source Source) (HistoryBudget, error) {
	if ctx.historyBudget == nil {
		return HistoryBudget{}, errors.New("history budget requires a workflow replay")
	}
	return ctx.historyBudget(source)
}
