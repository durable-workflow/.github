package worker

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/payload"
)

type sideEffectStep struct {
	result   avro.Value
	sequence int
}

func recordedSideEffect(ctx context.Context, event historyEvent, result json.RawMessage, reader replayPayloadReader) (replayStep, error) {
	if event.Recorded.IsZero() {
		return replayStep{}, errors.New("side-effect history has no recording time")
	}
	value, err := reader.readEnvelope(ctx, payload.SideEffectResult, result)
	if err != nil {
		return replayStep{}, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, cause: err}
	}
	return replayStep{
		resolved: event.Recorded, sideEffect: &sideEffectStep{result: value, sequence: event.Sequence},
	}, nil
}

func (r *workflowReplay) sideEffect(callback func() (avro.Value, error), destination any, source workflowcontext.Source) error {
	if err := r.canRun(); err != nil {
		return err
	}
	if r.cursor == len(r.steps) {
		if r.observing {
			// A query or update validation reads a committed snapshot, which
			// can end at a wake no workflow task has consumed yet (#339). The
			// side effect is the frontier: stop here, as a new timer or
			// activity does, without running its callback.
			return r.yield(nil)
		}
		if r.offline {
			r.fault = shapeMismatch(r.cursor+1, "side effect", "recorded completion",
				"side_effect_result_missing", "workflow authored a side effect beyond its recorded history", source)
			return r.fault
		}
		return r.recordSideEffect(callback, destination)
	}
	step := r.steps[r.cursor]
	if step.sideEffect == nil || step.raceSignal() != "" {
		return r.wrongCommand("side effect", step.kind(), source)
	}
	defer r.watch.pause()()
	if err := step.sideEffect.result.Decode(destination); err != nil {
		r.fault = &workflowHistoryDecodeError{
			event: "SideEffectRecorded", sequence: step.sideEffect.sequence, reason: "payload_type_mismatch", cause: err,
		}
		return r.fault
	}
	// The marker is synchronous within its turn and does not advance the clock.
	r.advanceReplayCursor()
	return nil
}

func (r *workflowReplay) recordSideEffect(callback func() (avro.Value, error), destination any) error {
	r.computingSideEffect = true
	defer func() { r.computingSideEffect = false }()
	value, err := callback()
	if r.fault != nil {
		return r.fault
	}
	if err != nil {
		r.fault = fmt.Errorf("compute side effect: %w", err)
		return r.fault
	}
	defer r.watch.pause()()
	frame, err := avro.EncodeValue(value)
	if err != nil {
		r.fault = fmt.Errorf("encode side effect: %w", err)
		return r.fault
	}
	size := base64.StdEncoding.EncodedLen(len(frame))
	if limit := r.payloadLimits.payload(); size > limit {
		r.fault = &workflowPayloadTooLarge{part: "side-effect value", bytes: size, limit: limit}
		return r.fault
	}
	if limit := r.payloadLimits.completion(); size > limit-r.sideEffectBytes {
		r.fault = &workflowPayloadTooLarge{part: "side-effect values", bytes: r.sideEffectBytes + size, limit: limit}
		return r.fault
	}
	blob := base64.StdEncoding.EncodeToString(frame)
	if err := value.Decode(destination); err != nil {
		r.fault = fmt.Errorf("decode side effect: %w", err)
		return r.fault
	}
	// Native assigns the command sequence from batch order.
	r.prefix = append(r.prefix, workflowCommand{
		Type: "record_side_effect", Result: &avroEnvelope{Codec: "avro", Blob: blob},
	})
	r.sideEffectBytes += size
	return nil
}
