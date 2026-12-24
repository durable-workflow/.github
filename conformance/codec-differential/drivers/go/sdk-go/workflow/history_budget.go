package workflow

import "go.durable-workflow.com/sdk/internal/workflowcontext"

// HistoryBudget is the Server's history budget for the run: how large its
// history was when the workflow task that first read the budget began, and
// whether the Server recommends continuing as new.
type HistoryBudget struct {
	// EventCount is the number of history events.
	EventCount int64
	// SizeBytes is the Server's measure of the history's size, and FanOut
	// the number of activities, children and other work the run opened.
	// Both are zero when the Server reported none.
	SizeBytes int64
	FanOut    int64
	// ContinueAsNewRecommended reports that the history reached one of the
	// Server's continue-as-new thresholds.
	ContinueAsNewRecommended bool
	// Pressure is HistoryBudgetOK, HistoryBudgetApproaching (at or past a
	// warning threshold) or HistoryBudgetContinueAsNew (at or past a
	// continue-as-new threshold). It is empty when the Server reported none.
	Pressure HistoryBudgetPressure
	// PressureDimensions names the measures behind Pressure.
	PressureDimensions []HistoryBudgetDimension
}

// HistoryBudgetPressure is how close a run's history is to the Server's
// continue-as-new thresholds.
type HistoryBudgetPressure string

const (
	// HistoryBudgetOK is below every warning threshold.
	HistoryBudgetOK HistoryBudgetPressure = "ok"
	// HistoryBudgetApproaching is at or past a warning threshold.
	HistoryBudgetApproaching HistoryBudgetPressure = "approaching"
	// HistoryBudgetContinueAsNew is at or past a continue-as-new threshold.
	HistoryBudgetContinueAsNew HistoryBudgetPressure = "continue_as_new_recommended"
)

// HistoryBudgetDimension names one measure of a run's history.
type HistoryBudgetDimension string

const (
	// HistoryBudgetEventCount is the number of history events.
	HistoryBudgetEventCount HistoryBudgetDimension = "event_count"
	// HistoryBudgetSizeBytes is the history's size.
	HistoryBudgetSizeBytes HistoryBudgetDimension = "size_bytes"
	// HistoryBudgetFanOut is the work the run opened.
	HistoryBudgetFanOut HistoryBudgetDimension = "fan_out"
)

// GetHistoryBudget reads the Server's history budget for the run. The
// first call at a point in the workflow records the workflow task's figures
// as a side effect, and replay returns the recorded reading, so a loop that
// continues as new on the Server's recommendation decides the same way on
// replay. Each call records one side effect. The Server's thresholds are
// 10,000 events, 5 MiB and a fan-out of 200 unless its operator changed
// them. The PHP SDK records the same reading.
func GetHistoryBudget(ctx Context) (HistoryBudget, error) {
	recorded, err := workflowcontext.ReadHistoryBudget(ctx.state(), workflowcontext.Caller())
	if err != nil {
		return HistoryBudget{}, err
	}
	budget := HistoryBudget{
		EventCount: recorded.EventCount, SizeBytes: recorded.SizeBytes, FanOut: recorded.FanOut,
		ContinueAsNewRecommended: recorded.ContinueAsNew, Pressure: HistoryBudgetPressure(recorded.Pressure),
	}
	for _, dimension := range recorded.PressureDimensions {
		budget.PressureDimensions = append(budget.PressureDimensions, HistoryBudgetDimension(dimension))
	}
	return budget, nil
}
