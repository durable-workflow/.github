package worker

import (
	"encoding/base64"
	"errors"
	"strconv"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// errStreamIdentityMissing refuses a stream emit when the claim gave no
// durable identity to derive idempotency keys from.
var errStreamIdentityMissing = errors.New("workflow_stream_command_identity_missing: workflow stream authoring requires a server-provided workflow_command_id or task_id")

// workflowStreamDirective is the workflow_stream member of a
// record_side_effect command (Server workflow-streams contract, version 1).
type workflowStreamDirective struct {
	Operation        string               `json:"operation"`
	StreamName       string               `json:"stream_name"`
	CommandIdentity  string               `json:"command_identity"`
	CommandOrdinal   int                  `json:"command_ordinal"`
	Items            []workflowStreamItem `json:"items,omitempty"`
	MaxPendingItems  int                  `json:"max_pending_items,omitempty"`
	ErrorReason      string               `json:"error_reason,omitempty"`
	RetentionSeconds int64                `json:"retention_seconds,omitempty"`
}

type workflowStreamItem struct {
	Payload          *avroEnvelope `json:"payload,omitempty"`
	PayloadCodec     string        `json:"payload_codec,omitempty"`
	PayloadReference string        `json:"payload_reference,omitempty"`
	ItemType         string        `json:"item_type,omitempty"`
	ContentType      string        `json:"content_type,omitempty"`
	IdempotencyKey   string        `json:"idempotency_key"`
}

// emitStream records a workflow stream directive at the replay frontier,
// or consumes its recorded side effect. Each directive takes the next
// ordinal, so a retried task derives the same idempotency keys.
func (r *workflowReplay) emitStream(directive workflowcontext.StreamDirective, source workflowcontext.Source) error {
	if err := r.canRun(); err != nil {
		return err
	}
	ordinal := r.streamOrdinal
	kind := "workflow stream " + directive.Operation
	if r.cursor < len(r.steps) {
		step := r.steps[r.cursor]
		if step.sideEffect == nil {
			return r.wrongCommand(kind, step.kind(), source)
		}
		r.streamOrdinal++
		r.advanceReplayCursor()
		return nil
	}
	if r.observing {
		return r.yield(nil)
	}
	if r.offline {
		r.fault = shapeMismatch(r.cursor+1, kind, "recorded completion",
			"side_effect_result_missing", "workflow emitted to a stream beyond its recorded history", source)
		return r.fault
	}
	if err := r.refuseUncovered("workflow streams", "write to"); err != nil {
		return err
	}
	if r.streamIdentity == "" {
		r.fault = errStreamIdentityMissing
		return r.fault
	}
	defer r.watch.pause()()
	wire := &workflowStreamDirective{
		Operation: directive.Operation, StreamName: directive.Name, CommandIdentity: r.streamIdentity,
		CommandOrdinal: ordinal, MaxPendingItems: directive.MaxPendingItems, ErrorReason: directive.ErrorReason,
		RetentionSeconds: directive.RetentionSeconds,
	}
	size := 0
	for index, item := range directive.Items {
		encoded := workflowStreamItem{
			PayloadReference: item.Reference, ItemType: item.ItemType, ContentType: item.ContentType,
			IdempotencyKey: "dw-stream:" + r.streamIdentity + ":" + strconv.Itoa(ordinal) + ":" + strconv.Itoa(index),
		}
		if item.Blob != "" {
			if limit := r.payloadLimits.payload(); len(item.Blob) > limit {
				r.fault = &workflowPayloadTooLarge{part: "workflow stream item", bytes: len(item.Blob), limit: limit}
				return r.fault
			}
			encoded.Payload, encoded.PayloadCodec = &avroEnvelope{Codec: "avro", Blob: item.Blob}, "avro"
			size += len(item.Blob)
		}
		wire.Items = append(wire.Items, encoded)
	}
	if limit := r.payloadLimits.completion(); size > limit-r.sideEffectBytes {
		r.fault = &workflowPayloadTooLarge{part: "side-effect values", bytes: r.sideEffectBytes + size, limit: limit}
		return r.fault
	}
	frame, err := avro.EncodeValue(avro.Null())
	if err != nil {
		r.fault = err
		return r.fault
	}
	r.prefix = append(r.prefix, workflowCommand{
		Type: "record_side_effect", Result: &avroEnvelope{Codec: "avro", Blob: base64.StdEncoding.EncodeToString(frame)},
		WorkflowStream: wire, source: source,
	})
	r.sideEffectBytes += size
	r.streamOrdinal++
	return nil
}
