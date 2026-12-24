package worker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/payload"
)

type recordedContinuation struct {
	sequence int
	input    avro.Value
	// The successor's workflow type and queue, the original run's, and the
	// build resolution that Native recorded, when it recorded one.
	successorType, successorQueue string
	originalType, originalQueue   string
	resolution                    string
}

// ReplayContinuation replays a continued run from a complete, unredacted
// Native schema 3 export and compares its final command with the linked
// successor's recorded input. It verifies both exports before invoking workflow
// code. Only the original run executes. The successor supplies the input.
// MaxBundleBytes applies to each export. SigningKey requires both signatures.
func ReplayContinuation(ctx context.Context, registry *Registry, original, successor []byte) error {
	return replayContinuation(ctx, registry, original, successor, nil)
}

// ReplayContinuationWithOptions is ReplayContinuation with replay limits,
// payload access and signature verification.
func ReplayContinuationWithOptions(ctx context.Context, registry *Registry, original, successor []byte, options ReplayOptions) error {
	return replayContinuation(ctx, registry, original, successor, []ReplayOptions{options})
}

func replayContinuation(ctx context.Context, registry *Registry, original, successor []byte, options []ReplayOptions) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	limit, err := replayBundleLimit(options)
	if err != nil {
		return err
	}
	if int64(len(original)) > limit || int64(len(successor)) > limit {
		return &ExportTooLarge{Limit: limit}
	}
	var signingKey string
	if len(options) == 1 {
		signingKey = options[0].SigningKey
	}
	first, err := decodeNativeContinuationExport(original, signingKey)
	if err != nil {
		return fmt.Errorf("original continuation export: %w", err)
	}
	next, err := decodeNativeContinuationExport(successor, signingKey)
	if err != nil {
		return fmt.Errorf("successor continuation export: %w", err)
	}
	reader, err := offlineReplayReader(options)
	if err != nil {
		return err
	}
	continuation, err := readContinuation(ctx, first, next, reader)
	if err != nil {
		return err
	}
	return replayDecodedExport(ctx, registry, options, first, false, reader, &continuation)
}

func decodeNativeContinuationExport(wire []byte, signingKey string) (*exportedHistoryBundle, error) {
	if err := verifyLegacyReplayEnvelope(wire, signingKey); err != nil {
		return nil, err
	}
	var bundle exportedHistoryBundle
	if err := json.Unmarshal(wire, &bundle); err != nil {
		return nil, err
	}
	if bundle.Schema != "durable-workflow.v2.history-export" || bundle.Version != 3 ||
		bundle.Workflow.SourceRuntime != "standalone_server" || bundle.ReplayBody != nil ||
		!bundle.Complete || bundle.Redaction == nil || bundle.Redaction.Applied ||
		len(bundle.Events) < 2 || bundle.Workflow.Last != len(bundle.Events) {
		return nil, errors.New("continuation replay requires a complete, unredacted Native schema 3 export")
	}
	for index, event := range bundle.Events {
		if event.Sequence != index+1 || event.Type == "" || (event.Kind != "" && event.Kind != event.Type) {
			return nil, errors.New("continuation replay requires ordered history events")
		}
	}
	return &bundle, nil
}

func readContinuation(ctx context.Context, first, next *exportedHistoryBundle, reader replayPayloadReader) (recordedContinuation, error) {
	events := withoutParentCloseRecords(first.Events, func(event exportedHistoryEvent) string { return event.Type })
	terminal, start := events[len(events)-1], next.Events[0]
	var closed struct {
		Sequence int    `json:"sequence"`
		RunID    string `json:"continued_to_run_id"`
		Number   int    `json:"continued_to_run_number"`
		LinkID   string `json:"workflow_link_id"`
		Reason   string `json:"closed_reason"`
		Build    struct {
			Resolution string `json:"resolution"`
		} `json:"build_transition"`
	}
	var opened struct {
		RunID       string `json:"workflow_run_id"`
		InstanceID  string `json:"workflow_instance_id"`
		Type        string `json:"workflow_type"`
		PreviousRun string `json:"continued_from_run_id"`
		LinkID      string `json:"workflow_link_id"`
	}
	if first.Workflow.Status != "completed" || first.Workflow.ClosedReason != "continued" ||
		terminal.Type != "WorkflowContinuedAsNew" || start.Type != "WorkflowStarted" ||
		json.Unmarshal(terminal.Payload, &closed) != nil || json.Unmarshal(start.Payload, &opened) != nil {
		return recordedContinuation{}, errors.New("workflow exports require a recorded continuation and successor start")
	}
	if closed.Reason != "continued" || closed.Sequence <= 0 || closed.RunID == "" || closed.LinkID == "" ||
		first.Workflow.InstanceID == "" || first.Workflow.InstanceID != next.Workflow.InstanceID ||
		first.Workflow.Type == "" || next.Workflow.Type == "" ||
		first.Workflow.RunID == "" || first.Workflow.RunID == next.Workflow.RunID ||
		first.Workflow.RunNumber < 1 || next.Workflow.RunNumber <= 1 ||
		closed.Number != next.Workflow.RunNumber || next.Workflow.RunNumber-1 != first.Workflow.RunNumber {
		return recordedContinuation{}, errors.New("workflow exports do not record the same continuation")
	}
	if closed.RunID != next.Workflow.RunID || opened.RunID != closed.RunID ||
		opened.InstanceID != next.Workflow.InstanceID || opened.Type != next.Workflow.Type ||
		opened.PreviousRun != first.Workflow.RunID || opened.LinkID != closed.LinkID {
		return recordedContinuation{}, errors.New("workflow exports do not record the same continuation link")
	}
	if next.Payloads.Codec != "avro" || !next.Payloads.Arguments.Available {
		return recordedContinuation{}, errors.New("workflow continuation is missing its recorded successor input")
	}
	envelope, err := parseExportPayload(next.Payloads.Arguments.Data)
	if err != nil {
		return recordedContinuation{}, fmt.Errorf("decode recorded successor input: %w", err)
	}
	if envelope == (replayEnvelope{}) {
		return recordedContinuation{}, errors.New("workflow continuation is missing its recorded successor input")
	}
	input, _, err := reader.openEnvelope(ctx, payload.WorkflowInput, envelope)
	if err != nil {
		return recordedContinuation{}, fmt.Errorf("decode recorded successor input: %w", err)
	}
	return recordedContinuation{
		sequence: closed.Sequence, input: input,
		successorType: next.Workflow.Type, successorQueue: next.Workflow.Queue,
		originalType: first.Workflow.Type, originalQueue: first.Workflow.Queue,
		resolution: closed.Build.Resolution,
	}, nil
}

func (r recordedContinuation) match(command *workflowCommand, historySequence int, source workflowcontext.Source, decode avro.DecodeOptions) error {
	if command == nil {
		return shapeMismatch(historySequence, "continue_as_new", "workflow continuation",
			"recorded_command_mismatch", "workflow suspended before replaying its continuation", source)
	}
	if command.Type != "continue_as_new" || command.Sequence != r.sequence || command.Arguments == nil {
		return shapeMismatch(historySequence, command.Type, "continue_as_new",
			"recorded_command_mismatch", "workflow command differs from the recorded continuation", command.source)
	}
	input, err := decode.DecodeBlob(command.Arguments.Blob)
	if err != nil {
		return err
	}
	if !input.Equal(r.input) {
		return shapeMismatch(historySequence, "continue_as_new", "workflow continuation",
			"recorded_command_detail_mismatch", "workflow continuation input differs from the recorded successor", command.source)
	}
	workflowType, queue := command.WorkflowType, command.TaskQueue
	if workflowType == "" {
		workflowType = r.originalType
	}
	if queue == "" {
		queue = r.originalQueue
	}
	var detail string
	switch {
	case workflowType != r.successorType:
		detail = "workflow continuation type differs from the recorded successor"
	case queue != r.successorQueue && r.originalQueue != "" && r.successorQueue != "":
		detail = "workflow continuation task queue differs from the recorded successor"
	case r.resolution != "" && (command.TargetBuild == "promoted") != (r.resolution == "promoted"):
		// No target and an inherited target both keep the current build.
		detail = "workflow continuation target build differs from the recorded build resolution"
	}
	if detail != "" {
		return shapeMismatch(historySequence, "continue_as_new", "workflow continuation",
			"recorded_command_detail_mismatch", detail, command.source)
	}
	return nil
}
