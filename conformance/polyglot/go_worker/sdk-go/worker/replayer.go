package worker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"math"
	"strings"
	"time"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/worker/internal/failure"
	"go.durable-workflow.com/sdk/worker/interop"
)

type exportedHistoryEvent struct {
	historyEvent
	Type           string          `json:"type"`
	WorkflowTaskID json.RawMessage `json:"workflow_task_id"`
}

type exportedPayload struct {
	Available bool            `json:"available"`
	Codec     string          `json:"codec"`
	Data      json.RawMessage `json:"data"`
}

type exportedHistoryBundle struct {
	Schema     string          `json:"schema"`
	Version    int             `json:"schema_version"`
	Complete   bool            `json:"history_complete"`
	ReplayBody json.RawMessage `json:"replay_body"`
	Workflow   struct {
		Type          string    `json:"workflow_type"`
		InstanceID    string    `json:"instance_id"`
		RunNumber     int       `json:"run_number"`
		Queue         string    `json:"queue"`
		ClosedReason  string    `json:"closed_reason"`
		Status        string    `json:"status"`
		RunID         string    `json:"run_id"`
		SourceRuntime string    `json:"source_runtime"`
		StartedAt     time.Time `json:"started_at"`
		Last          int       `json:"last_history_sequence"`
	} `json:"workflow"`
	Redaction *struct {
		Applied bool `json:"applied"`
	} `json:"redaction"`
	Payloads struct {
		Codec     string          `json:"codec"`
		Arguments exportedPayload `json:"arguments"`
		Output    exportedPayload `json:"output"`
	} `json:"payloads"`
	Events []exportedHistoryEvent `json:"history_events"`
	Turns  json.RawMessage        `json:"workflow_task_turns"`
	Inputs json.RawMessage        `json:"workflow_task_turn_inputs"`
	Tasks  json.RawMessage        `json:"tasks"`
}

const defaultReplayBundleLimit = 64 << 20
const defaultReplayTimeout = 30 * time.Second

// ReplayOptions controls offline replay limits. A zero MaxBundleBytes uses
// the default maximum of 64 MiB per export.
type ReplayOptions struct {
	MaxBundleBytes int64
	// ExternalPayloads supplies the exact stored bytes of referenced payloads
	// used for replay, keyed by runtime reference ID. Keep the map and its slices
	// unchanged while replay runs. Replay does not make network requests.
	ExternalPayloads map[string][]byte
	// PayloadCodec opens protected Avro frames. The zero value reads ordinary
	// Avro. Replay uses the codec only to read recorded frames.
	PayloadCodec payload.Codec
	// PayloadNamespace is the exact namespace that owned the recorded payloads.
	// It is required when PayloadCodec has a Protector. Supply it from trusted
	// configuration. Replay does not derive it from the export.
	PayloadNamespace string
	// ConditionBindings associate recorded predicates with equivalent Go
	// predicates for this offline replay. Each binding matches one occurrence
	// and its recorded fingerprint.
	ConditionBindings []interop.ConditionBinding
	// SigningKey requires a valid signature on portable history exports,
	// paired continuation exports, and legacy Native exports that rely on
	// completed child-resume task evidence.
	SigningKey string
	// AcceptChangedArguments names the activity types and signals whose
	// arguments may differ from the recorded ones. Replay reports any other
	// changed argument of an activity, a local activity or a signal to another
	// workflow as a ShapeMismatch.
	AcceptChangedArguments []string
	// ArgumentsNotCompared is called with a description of each step whose
	// recorded arguments can't be read, for example without their key.
	ArgumentsNotCompared func(step string)
}

// ExportTooLarge reports an export that exceeds the configured byte limit.
// File is set when replaying a directory.
type ExportTooLarge struct {
	File  string
	Limit int64
}

func (err *ExportTooLarge) Error() string {
	if err.File != "" {
		return fmt.Sprintf("export_too_large: history export %q exceeds %d bytes", err.File, err.Limit)
	}
	return fmt.Sprintf("export_too_large: history export exceeds %d bytes", err.Limit)
}

// ReplayDirectory replays the JSON bundles in the root of a filesystem in
// filename order. For a local directory, open it with os.OpenRoot and pass its
// FS to keep resolution within that directory. Each bundle has the limits
// documented by ReplayExport. The first error includes the bundle name.
func ReplayDirectory(ctx context.Context, registry *Registry, directory fs.FS) error {
	return replayDirectory(ctx, registry, directory, nil)
}

// ReplayDirectoryWithOptions is ReplayDirectory with replay limits, payload
// access and condition bindings.
func ReplayDirectoryWithOptions(ctx context.Context, registry *Registry, directory fs.FS, options ReplayOptions) error {
	return replayDirectory(ctx, registry, directory, []ReplayOptions{options})
}

func replayDirectory(ctx context.Context, registry *Registry, directory fs.FS, options []ReplayOptions) error {
	if directory == nil {
		return errors.New("workflow replay requires a directory")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	limit, err := replayBundleLimit(options)
	if err != nil {
		return err
	}
	reader, err := offlineReplayReader(options)
	if err != nil {
		return err
	}
	entries, err := fs.ReadDir(directory, ".")
	if err != nil {
		return err
	}
	found := false
	for _, entry := range entries {
		name := entry.Name()
		if !entry.Type().IsRegular() || !strings.HasSuffix(name, ".json") {
			continue
		}
		found = true
		if err := ctx.Err(); err != nil {
			return err
		}
		bundle, err := readReplayBundle(directory, name, limit)
		if err != nil {
			return err
		}
		if err := replayExport(ctx, registry, bundle, options, reader); err != nil {
			return fmt.Errorf("replay history export %q: %w", name, err)
		}
	}
	if !found {
		return errors.New("workflow replay directory contains no JSON history exports")
	}
	return nil
}

func readReplayBundle(directory fs.FS, name string, limit int64) ([]byte, error) {
	file, err := directory.Open(name)
	if err != nil {
		return nil, fmt.Errorf("open history export %q: %w", name, err)
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return nil, fmt.Errorf("stat history export %q: %w", name, err)
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("history export %q is not a regular file", name)
	}
	if info.Size() > limit {
		return nil, &ExportTooLarge{File: name, Limit: limit}
	}
	bundle, err := io.ReadAll(io.LimitReader(file, limit+1))
	if err != nil {
		return nil, fmt.Errorf("read history export %q: %w", name, err)
	}
	if int64(len(bundle)) > limit {
		return nil, &ExportTooLarge{File: name, Limit: limit}
	}
	return bundle, nil
}

func replayBundleLimit(options []ReplayOptions) (int64, error) {
	if len(options) > 1 {
		return 0, errors.New("workflow replay accepts one ReplayOptions value")
	}
	if len(options) == 0 || options[0].MaxBundleBytes == 0 {
		return defaultReplayBundleLimit, nil
	}
	limit := options[0].MaxBundleBytes
	if limit < 0 || limit == math.MaxInt64 {
		return 0, errors.New("invalid workflow replay bundle limit")
	}
	return limit, nil
}

// ReplayExport cold-replays a complete, unredacted history export using the
// same Registry and ordered command matcher as the worker. The sequential
// runtime supports ordinary runs with remote activities and timers, including
// workflow failures and completed cooperative cancellation cleanup
// at a recorded timer, signal, or remote activity wait.
// Tracked exports require closed turns and durable evidence for each resumed
// wait the workflow replays, including recorded cancellation deliveries.
// A legacy Native export can prove an unrecorded plain child application with
// its integrity-verified completed resume task and the next turn's command.
// The default input limit is 64 MiB, configurable with ReplayExportWithOptions. Replay
// uses a 30-second execution deadline when ctx has none. Portable revision 1
// exports are verified before replay. SigningKey requires a valid signature. For
// legacy exports, verify integrity separately when the origin requires it.
func ReplayExport(ctx context.Context, registry *Registry, export []byte) error {
	return replayExportBundle(ctx, registry, export, nil)
}

// ReplayExportWithOptions is ReplayExport with replay limits, payload access,
// condition bindings and signature verification.
func ReplayExportWithOptions(ctx context.Context, registry *Registry, export []byte, options ReplayOptions) error {
	return replayExportBundle(ctx, registry, export, []ReplayOptions{options})
}

func replayExportBundle(ctx context.Context, registry *Registry, export []byte, options []ReplayOptions) error {
	limit, err := replayBundleLimit(options)
	if err != nil {
		return err
	}
	if int64(len(export)) > limit {
		return &ExportTooLarge{Limit: limit}
	}
	reader, err := offlineReplayReader(options)
	if err != nil {
		return err
	}
	return replayExport(ctx, registry, export, options, reader)
}

func replayExport(ctx context.Context, registry *Registry, export []byte, options []ReplayOptions, reader replayPayloadReader) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	bundle, portable, err := decodeReplayExport(export, options)
	if err != nil {
		return err
	}
	return replayDecodedExport(ctx, registry, options, bundle, portable, reader, nil)
}

func replayDecodedExport(ctx context.Context, registry *Registry, options []ReplayOptions, bundle *exportedHistoryBundle, portable bool, reader replayPayloadReader, continuation *recordedContinuation) error {
	var err error
	tracked := bundle.Version == 3 || (portable && (bundle.Turns != nil || bundle.Inputs != nil))
	var turns workflowTurnProjection
	if tracked {
		if err := json.Unmarshal(bundle.Turns, &turns.Turns); err != nil || len(turns.Turns) == 0 {
			return errors.New("tracked workflow export requires recorded turns")
		}
	}
	if !portable && (!bundle.Complete || bundle.Redaction == nil || bundle.Redaction.Applied) {
		return errors.New("workflow replay requires a complete, unredacted history export")
	}
	if len(bundle.Events) < 2 || bundle.Workflow.Last != len(bundle.Events) {
		return errors.New("workflow history export is incomplete")
	}
	if bundle.Events[len(bundle.Events)-1].Sequence != bundle.Workflow.Last {
		return errors.New("workflow history export is missing its recorded outcome")
	}
	events := withoutParentCloseRecords(bundle.Events, func(event exportedHistoryEvent) string { return event.Type })
	terminal := events[len(events)-1]
	events = events[:len(events)-1]
	history := make([]historyEvent, 0, len(events))
	for _, event := range events {
		event.Kind = event.Type
		event.TaskID = event.WorkflowTaskID
		history = append(history, event.historyEvent)
	}
	var outputBlob string
	var recordedOutput avro.Value
	var recordedFailure *failure.Application
	var recordedCancellation *cancellationReplay
	var timeoutCleanup string
	execution, cancel := replayExecutionContext(ctx)
	defer cancel()
	serverClosed := false
	if continuation == nil && ((bundle.Workflow.Status == "cancelled" && terminal.Type == "WorkflowCancelled") ||
		(bundle.Workflow.Status == "terminated" && terminal.Type == "WorkflowTerminated")) {
		// An immediate cancel or a terminate closes the run in one Server
		// transaction that workflow code authored none of. Replay checks
		// the history before the request, as a query does.
		closed := terminal.historyEvent
		closed.Kind = terminal.Type
		full := append(history[:len(history):len(history)], closed)
		if kept := withoutServerClose(full); len(kept) < len(full) {
			history, serverClosed = kept, true
		}
	}
	if continuation == nil && bundle.Workflow.Status == "failed" && bundle.Workflow.ClosedReason == "timed_out" &&
		terminal.Type == "WorkflowTimedOut" {
		recordedCancellation, timeoutCleanup, err = readTimeoutCleanupReplay(bundle, history, terminal)
		if errors.Is(err, errTimedOutByServer) {
			// The Server timed the run out. Replay checks the history
			// before the close, as a query reads it.
			history, serverClosed = withoutTimeoutClose(history), true
			recordedCancellation, err = readCancellationHistory(history, bundle.Workflow.RunID)
		}
		if err != nil {
			return err
		}
	}
	switch {
	case continuation != nil:
		// ReplayContinuation already verified the outcome and the successor.
	case timeoutCleanup != "":
		// readTimeoutCleanupReplay read the worker's cleanup outcome.
	case serverClosed:
		// The workflow only has to replay the history before the close.
	case bundle.Workflow.Status == "completed" && terminal.Type == "WorkflowCompleted":
		outputBlob, recordedOutput, err = readExportCompletion(execution, terminal, bundle.Payloads.Output, reader)
	case bundle.Workflow.Status == "failed" && terminal.Type == "WorkflowFailed":
		recordedFailure, err = readExportFailure(terminal, bundle.Payloads.Output, reader)
	case bundle.Workflow.Status == "cancelled" && terminal.Type == "WorkflowCancelled":
		recordedCancellation, err = readCancellationReplay(bundle, history, terminal.historyEvent)
		var closed cancelledByServer
		if errors.As(err, &closed) {
			history, serverClosed = closed.before(history), true
			recordedCancellation, err = readCancellationHistory(history, bundle.Workflow.RunID)
		}
	default:
		return errors.New("workflow history export has an unsupported run outcome")
	}
	if err != nil {
		return err
	}
	if !bundle.Payloads.Arguments.Available {
		return errors.New("workflow history export is missing its input")
	}
	if bundle.Workflow.StartedAt.IsZero() {
		return errors.New("workflow history export is missing its start time")
	}
	if registry == nil {
		return errors.New("workflow replay requires a registry")
	}
	declaration, err := registry.declaration()
	if err != nil {
		return err
	}
	handler, found := declaration.WorkflowHandlers[bundle.Workflow.Type]
	if !found {
		return errors.New("exported workflow type is not registered")
	}
	input, err := reader.handlerArgument(execution, payload.WorkflowInput, bundle.Payloads.Codec, bundle.Payloads.Arguments.Data, handler.unitInput)
	if err != nil {
		return err
	}
	flags, err := turns.snapshotBehaviorFlags(history, false)
	if err != nil {
		return err
	}
	start, err := workflowStartLength(history)
	if err != nil {
		return err
	}
	redrive, err := readRedriveStart(history[start-1])
	if err != nil {
		return err
	}
	startedAt := bundle.Workflow.StartedAt
	if redrive != nil {
		startedAt = redrive.Anchor
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	var conditionBindings []interop.ConditionBinding
	var runID string
	if portable {
		runID = bundle.Workflow.RunID
	}
	if len(options) == 1 {
		for _, binding := range options[0].ConditionBindings {
			if binding.WorkflowType == bundle.Workflow.Type {
				conditionBindings = append(conditionBindings, binding)
			}
		}
	}
	replayed, _ := runWorkflowReplay(execution, history, startedAt, input, handler, replayOptions{
		offline: true, behaviorFlags: flags,
		updateHandlers: declaration.UpdateHandlers[bundle.Workflow.Type],
		signalHandlers: declaration.SignalHandlers[bundle.Workflow.Type],
		reader:         reader, turns: turns.Turns, conditionBindings: conditionBindings,
		runID: runID, cancellation: recordedCancellation, continuation: continuation,
		identity:    workflowcontext.Identity{WorkflowID: bundle.Workflow.InstanceID, RunID: bundle.Workflow.RunID},
		closingTask: workflowClosingTask(terminal.Type, terminal.WorkflowTaskID),
	})
	source := workflowcontext.Source{File: handler.site.File, Line: handler.site.Line}
	if serverClosed {
		// What the workflow would have returned next was never recorded.
		if replayed.workflowReturnedError {
			return nil
		}
		return replayed.err
	}
	if timeoutCleanup != "" {
		return matchTimeoutCleanupReplay(replayed, recordedCancellation, timeoutCleanup, bundle.Workflow.Last, source)
	}
	if recordedCancellation != nil {
		return matchCancelledReplay(replayed, recordedCancellation, bundle.Workflow.Last, source)
	}
	if recordedFailure != nil {
		return matchExportFailure(replayed, recordedFailure, bundle.Workflow.Last, source, reader.codec.DecodeOptions)
	}
	if replayed.err != nil {
		return replayed.err
	}
	if continuation != nil {
		return continuation.match(replayed.command, bundle.Workflow.Last, source, reader.codec.DecodeOptions)
	}
	if replayed.command == nil {
		return shapeMismatch(bundle.Workflow.Last, "complete_workflow", "workflow completion",
			"recorded_command_mismatch", "workflow suspended before replaying its completion", source)
	}
	if replayed.command.Type != "complete_workflow" {
		return shapeMismatch(bundle.Workflow.Last, replayed.command.Type, "complete_workflow",
			"recorded_command_mismatch", "workflow emitted a new command before its recorded completion", replayed.command.source)
	}
	if replayed.command.Result.Blob != outputBlob {
		// Writers can encode equivalent Avro maps in different key orders.
		output, err := reader.codec.DecodeOptions.DecodeBlob(replayed.command.Result.Blob)
		if err != nil {
			return err
		}
		if !output.Equal(recordedOutput) {
			return shapeMismatch(bundle.Workflow.Last, "workflow result", "workflow result",
				"recorded_command_detail_mismatch", "workflow result differs from its recorded completion", source)
		}
	}
	return nil
}

func readExportCompletion(ctx context.Context, terminal exportedHistoryEvent, output exportedPayload, reader replayPayloadReader) (string, avro.Value, error) {
	var completed struct {
		Output json.RawMessage `json:"output"`
	}
	if err := json.Unmarshal(terminal.Payload, &completed); err != nil {
		return "", avro.Value{}, err
	}
	if !output.Available || output.Codec != "avro" {
		return "", avro.Value{}, errors.New("workflow history export has an inconsistent Avro completion")
	}
	result, err := parseReplayEnvelope(completed.Output)
	if err != nil {
		return "", avro.Value{}, err
	}
	summary, err := parseExportPayload(output.Data)
	if err != nil {
		return "", avro.Value{}, err
	}
	if result == (replayEnvelope{}) || result != summary {
		return "", avro.Value{}, errors.New("workflow history export has an inconsistent Avro completion")
	}
	value, blob, err := reader.openEnvelope(ctx, payload.WorkflowResult, result)
	return blob, value, err
}

func readExportFailure(terminal exportedHistoryEvent, output exportedPayload, reader replayPayloadReader) (*failure.Application, error) {
	var event struct {
		Type         string `json:"exception_type"`
		Message      string `json:"message"`
		NonRetryable *bool  `json:"non_retryable"`
		Exception    struct {
			Details *failure.Details `json:"details"`
		} `json:"exception"`
	}
	if err := json.Unmarshal(terminal.Payload, &event); err != nil {
		return nil, err
	}
	if output.Available || output.Codec != "" || (len(output.Data) != 0 && string(output.Data) != "null") ||
		event.Type == "" || event.Message == "" || event.NonRetryable == nil {
		return nil, errors.New("workflow history export is missing a consistent classified failure")
	}
	details := event.Exception.Details
	if details != nil {
		if reader.codec.Protector != nil && !reader.codec.AllowPlainRead {
			return nil, unsupportedFailureDetails()
		}
		if details.Codec != "avro" {
			return nil, errors.New("workflow failure details require the Avro codec")
		}
		if _, err := reader.codec.DecodeOptions.DecodeBlob(details.Blob); err != nil {
			return nil, err
		}
	}
	return &failure.Application{Type: event.Type, Message: event.Message, NonRetryable: *event.NonRetryable, Details: details}, nil
}

func matchExportFailure(replayed replayResult, recorded *failure.Application, sequence int, source workflowcontext.Source, decode avro.DecodeOptions) error {
	if replayed.err != nil && !replayed.workflowReturnedError {
		return replayed.err
	}
	if replayed.err == nil || len(replayed.prefix) != 0 {
		return shapeMismatch(sequence, "workflow failure", "different workflow outcome", "recorded_command_mismatch",
			"workflow did not return an error at its recorded outcome", source)
	}
	actual := workflowRunFailure(replayed.err)
	if actual.Type != recorded.Type || actual.Message != recorded.Message || actual.NonRetryable != recorded.NonRetryable ||
		!sameFailureDetails(actual.Details, recorded.Details, decode) {
		return shapeMismatch(sequence, "workflow failure", "workflow failure", "recorded_command_detail_mismatch",
			"workflow failure differs from its recorded outcome", source)
	}
	return nil
}

func sameFailureDetails(left, right *failure.Details, decode avro.DecodeOptions) bool {
	if left == nil || right == nil {
		return left == right
	}
	if left.Blob == right.Blob {
		return true
	}
	first, firstErr := decode.DecodeBlob(left.Blob)
	second, secondErr := decode.DecodeBlob(right.Blob)
	return firstErr == nil && secondErr == nil && first.Equal(second)
}

func replayExecutionContext(ctx context.Context) (context.Context, context.CancelFunc) {
	if _, bounded := ctx.Deadline(); bounded {
		return context.WithCancel(ctx)
	}
	return context.WithTimeout(ctx, defaultReplayTimeout)
}
