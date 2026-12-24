package workflow

import (
	"fmt"
	"time"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/streamname"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// MaxStreamAppendItems is the most items one workflow stream append takes.
const MaxStreamAppendItems = 100

// StreamItem is one item a workflow emits to a run-scoped stream. Set
// Payload, which is Avro-encoded, or PayloadReference for a payload already
// in external storage.
type StreamItem struct {
	Payload          any
	PayloadReference string
	// ItemType tags the item for readers, up to 64 bytes.
	ItemType string
	// ContentType describes the payload, up to 191 bytes.
	ContentType string
}

// StreamAppendOptions bound an append. MaxPendingItems, when positive, makes
// the Server refuse the task's completion with stream_full once the stream's
// unread backlog would pass it. It is at most 10000, the Server's default.
type StreamAppendOptions struct {
	MaxPendingItems int
}

// AppendStream emits items to the run's named output stream, opening it
// on the first append. Readers see them through client.WorkflowStream.
//
// The append is recorded with the workflow task, like SideEffect, and
// replay does not emit it again. Each item's idempotency key derives from
// the task and the append's position, so a retried task keeps its offsets.
// An append does not wait and does not advance Now.
func AppendStream(ctx Context, name string, items ...StreamItem) error {
	return appendStream(ctx, workflowcontext.Caller(), name, StreamAppendOptions{}, items)
}

// AppendStreamWithOptions is AppendStream with a backlog limit.
func AppendStreamWithOptions(ctx Context, name string, options StreamAppendOptions, items ...StreamItem) error {
	return appendStream(ctx, workflowcontext.Caller(), name, options, items)
}

func appendStream(ctx Context, source workflowcontext.Source, name string, options StreamAppendOptions, items []StreamItem) error {
	if err := streamname.Check(name); err != nil {
		return err
	}
	if len(items) == 0 || len(items) > MaxStreamAppendItems {
		return fmt.Errorf("a workflow stream append takes 1 to %d items", MaxStreamAppendItems)
	}
	if options.MaxPendingItems < 0 || options.MaxPendingItems > 10000 {
		return fmt.Errorf("max pending items must be 1 to 10000")
	}
	directive := workflowcontext.StreamDirective{Operation: "append", Name: name, MaxPendingItems: options.MaxPendingItems}
	for index, item := range items {
		encoded := workflowcontext.StreamItem{Reference: item.PayloadReference, ItemType: item.ItemType, ContentType: item.ContentType}
		if len(item.ItemType) > 64 || len(item.ContentType) > 191 || len(item.PayloadReference) > 191 {
			return fmt.Errorf("workflow stream item %d: item type is at most 64 bytes, content type and reference at most 191", index)
		}
		switch {
		case item.PayloadReference != "" && item.Payload != nil:
			return fmt.Errorf("workflow stream item %d: set a payload or a payload reference, not both", index)
		case item.PayloadReference == "":
			value, err := avro.ValueOf(item.Payload)
			if err != nil {
				return fmt.Errorf("workflow stream item %d: %w", index, err)
			}
			if encoded.Blob, err = avro.EncodeBlob(value); err != nil {
				return fmt.Errorf("workflow stream item %d: %w", index, err)
			}
		}
		directive.Items = append(directive.Items, encoded)
	}
	return workflowcontext.EmitStream(ctx.state(), directive, source)
}

// CloseStream ends the run's named stream normally. Readers can read its
// items until retention passes; zero keeps the Server's default of one
// hour, and the longest is 30 days.
func CloseStream(ctx Context, name string, retention time.Duration) error {
	return finishStream(ctx, workflowcontext.Caller(), name, "", retention)
}

// FailStream ends the run's named stream with an error reason readers see,
// up to 191 bytes.
func FailStream(ctx Context, name, reason string, retention time.Duration) error {
	if err := streamname.Reason(reason); err != nil {
		return err
	}
	return finishStream(ctx, workflowcontext.Caller(), name, reason, retention)
}

func finishStream(ctx Context, source workflowcontext.Source, name, reason string, retention time.Duration) error {
	if err := streamname.Check(name); err != nil {
		return err
	}
	directive := workflowcontext.StreamDirective{Operation: "close", Name: name, ErrorReason: reason}
	if reason != "" {
		directive.Operation = "error"
	}
	if retention != 0 {
		seconds, err := streamname.Retention(retention)
		if err != nil {
			return err
		}
		directive.RetentionSeconds = seconds
	}
	return workflowcontext.EmitStream(ctx.state(), directive, source)
}
