package worker

import (
	"errors"
	"slices"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// historyBudgetRecordType tags the side effect, so replay never reads another
// side effect as a budget. The PHP SDK records the same value.
const historyBudgetRecordType = "durable-workflow.history-budget"

var (
	historyBudgetPressures  = []string{"ok", "approaching", "continue_as_new_recommended"}
	historyBudgetDimensions = []string{"event_count", "size_bytes", "fan_out"}
)

// historyBudgetRecord is the recorded reading.
type historyBudgetRecord struct {
	Type          string   `json:"type"`
	EventCount    int64    `json:"event_count"`
	SizeBytes     *int64   `json:"size_bytes"`
	FanOut        *int64   `json:"fan_out"`
	ContinueAsNew bool     `json:"continue_as_new_recommended"`
	Pressure      *string  `json:"pressure"`
	Dimensions    []string `json:"pressure_dimensions"`
}

// historyBudgetClaim is the workflow task's history budget.
type historyBudgetClaim struct {
	TotalEvents   *int64   `json:"total_history_events"`
	SizeBytes     *int64   `json:"history_size_bytes"`
	FanOut        *int64   `json:"history_fan_out"`
	ContinueAsNew *bool    `json:"continue_as_new_recommended"`
	Pressure      *string  `json:"history_budget_pressure"`
	Dimensions    []string `json:"history_budget_pressure_dimensions"`
}

// record is the claim's reading. Missing or malformed figures fall back to
// the history the worker received, as in the PHP SDK.
func (claim historyBudgetClaim) record(lastSequence int) historyBudgetRecord {
	count := func(value *int64) *int64 {
		if value == nil || *value < 0 {
			return nil
		}
		return value
	}
	record := historyBudgetRecord{
		Type: historyBudgetRecordType, EventCount: int64(lastSequence),
		SizeBytes: count(claim.SizeBytes), FanOut: count(claim.FanOut),
		ContinueAsNew: claim.ContinueAsNew != nil && *claim.ContinueAsNew,
		Dimensions:    []string{},
	}
	if total := count(claim.TotalEvents); total != nil {
		record.EventCount = *total
	}
	if claim.Pressure != nil && slices.Contains(historyBudgetPressures, *claim.Pressure) {
		record.Pressure = claim.Pressure
	}
	for _, dimension := range claim.Dimensions {
		if slices.Contains(historyBudgetDimensions, dimension) {
			record.Dimensions = append(record.Dimensions, dimension)
		}
	}
	return record
}

func (record historyBudgetRecord) valid() bool {
	nonNegative := func(value *int64) bool { return value == nil || *value >= 0 }
	if record.Type != historyBudgetRecordType || record.EventCount < 0 || !nonNegative(record.SizeBytes) ||
		!nonNegative(record.FanOut) || (record.Pressure != nil && !slices.Contains(historyBudgetPressures, *record.Pressure)) {
		return false
	}
	for _, dimension := range record.Dimensions {
		if !slices.Contains(historyBudgetDimensions, dimension) {
			return false
		}
	}
	return true
}

func (record historyBudgetRecord) reading() workflowcontext.HistoryBudget {
	budget := workflowcontext.HistoryBudget{
		EventCount: record.EventCount, ContinueAsNew: record.ContinueAsNew,
		PressureDimensions: slices.Clone(record.Dimensions),
	}
	if record.SizeBytes != nil {
		budget.SizeBytes = *record.SizeBytes
	}
	if record.FanOut != nil {
		budget.FanOut = *record.FanOut
	}
	if record.Pressure != nil {
		budget.Pressure = *record.Pressure
	}
	return budget
}

// readHistoryBudget records the workflow task's history budget as a side
// effect, or replays the recorded reading.
func (r *workflowReplay) readHistoryBudget(source workflowcontext.Source) (workflowcontext.HistoryBudget, error) {
	sequence := r.cursor + 1
	if r.cursor < len(r.steps) && r.steps[r.cursor].sideEffect != nil {
		sequence = r.steps[r.cursor].sideEffect.sequence
	}
	mismatch := func() (workflowcontext.HistoryBudget, error) {
		r.fault = shapeMismatch(sequence, "history budget", "side effect", "history_budget_record_mismatch",
			"the recorded side effect is not a history budget reading", source)
		return workflowcontext.HistoryBudget{}, r.fault
	}
	var record historyBudgetRecord
	err := r.sideEffect(func() (avro.Value, error) {
		if r.historyBudget == nil {
			return avro.Value{}, errors.New("the workflow task carries no history budget")
		}
		return avro.ValueOf(*r.historyBudget)
	}, &record, source)
	var decode *workflowHistoryDecodeError
	if errors.As(err, &decode) && decode.event == "SideEffectRecorded" {
		return mismatch()
	}
	if err != nil {
		return workflowcontext.HistoryBudget{}, err
	}
	if !record.valid() {
		return mismatch()
	}
	return record.reading(), nil
}
