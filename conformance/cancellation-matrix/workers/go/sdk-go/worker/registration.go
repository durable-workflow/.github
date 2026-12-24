package worker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/metrics"
	"go.durable-workflow.com/sdk/payload"
	"go.durable-workflow.com/sdk/worker/internal/failure"
	"go.durable-workflow.com/sdk/workflow"
)

const (
	protocolVersion          = "1.20"
	protocolHeader           = "X-Durable-Workflow-Protocol-Version"
	workflowTurnsProtocol    = "1.24"
	workflowTurnsCapability  = "workflow_task_turns"
	flagReaderCapability     = "sdk_behavior_flags_reader"
	childTurnInputCapability = "plain_child_turn_inputs"
	outcomeInputCapability   = "command_outcome_turn_inputs"
	stagedPatchesCapability  = "staged_workflow_patches"
	workerPollResponseBudget = 5 * time.Second
	// silentPollBudget is how much longer than the Server's wait a poll may
	// take when the HTTP client has no timeout. It leaves time for a large
	// history page on a slow connection.
	silentPollBudget = 30 * time.Second
)

var registrationTokenPattern = regexp.MustCompile(`^[0-9a-f]{32}$`)

// Config configures a worker incarnation on one task queue.
type Config struct {
	// Endpoint is the Server base URL before /api.
	Endpoint string
	// Namespace defaults to "default".
	Namespace string
	// Token authenticates requests to the Server.
	Token string
	// WorkerID is a UTF-8 name of 1 to 255 bytes. Each worker process needs one
	// of its own: when a second process registers the same ID in a namespace,
	// the first one stops with a *WorkerIDInUseError.
	WorkerID string
	// TaskQueue is a UTF-8 name of 1 to 255 bytes.
	TaskQueue string
	// BuildID names the build of the workflow code this worker runs, as a
	// UTF-8 name of 1 to 255 bytes. Empty registers an unversioned worker,
	// as before v1.1.0. When the live workers for a workflow type on the
	// task queue report exactly one build ID, the Server pins each new run
	// of that type to the build, and only workers with that build ID claim
	// the run's workflow tasks. A run started without a pin can be claimed
	// by a worker of any build.
	BuildID string
	// HTTPClient overrides HTTP transport and redirect handling.
	HTTPClient *http.Client
	// PollTimeout is how long the Server may hold a poll open while it waits
	// for a task. Zero uses the one-second default. A negative value requests
	// an immediate poll. Other values must be whole seconds up to one minute.
	// The worker sends its wait with each poll, so the Server's
	// DW_WORKER_POLL_TIMEOUT doesn't change it.
	// With an explicit setting and a finite HTTP client timeout, polls get at
	// least five additional seconds to receive the response. If the HTTP
	// client has no timeout, a poll ends 30 seconds after this wait. The
	// request context can still cancel a poll.
	PollTimeout time.Duration
	// MaxConcurrentWorkflowTasks is the number of workflow tasks the worker
	// runs at once. MaxConcurrentActivityTasks is the same limit for
	// activity tasks. Zero uses the default of 10, as in the other Durable
	// Workflow SDKs. Use 1 for serial execution within a task family. Each
	// family keeps one long poll open and claims another task while earlier
	// tasks run, so handlers, the metrics recorder, the logger and the
	// payload protector must be safe for concurrent use. Queries and update
	// validation run one at a time.
	MaxConcurrentWorkflowTasks int
	MaxConcurrentActivityTasks int
	// OnRegistered is called synchronously after the Server confirms registration.
	// The callback receives the sorted workflow and activity names sent to the
	// Server. If it panics, Register attempts to deregister and returns an error.
	OnRegistered func(HandlerTypes)
	// WorkflowWarningAfter defaults to five seconds.
	WorkflowWarningAfter time.Duration
	// WorkflowDebugger suppresses slow-code warnings. Lease deadlines still apply.
	WorkflowDebugger bool
	// SupportedPatchIDs declares the staged changes this worker can replay.
	// For these IDs, workflow.Patched returns false until the Server activates
	// the change. An ordinary change needs no entry here: new runs then take
	// the patched branch at once. A nil slice turns staged patches off.
	SupportedPatchIDs []string
	// ShutdownTimeout is the managed worker's grace period for in-flight
	// callbacks before cancellation, and for reports the Server hasn't
	// answered. Zero defaults to 20 seconds.
	ShutdownTimeout time.Duration
	// RefusedTokenTimeout is how long a running worker keeps trying while the
	// Server refuses one kind of its requests with 401 or 403. After that,
	// Run returns a TokenRefusedError. Each kind of request counts by itself,
	// so refused heartbeats stop a worker whose polls succeed. Zero defaults
	// to five minutes. A negative value stops at the first refusal.
	RefusedTokenTimeout time.Duration
	// ChangedArguments is what a replay does when the workflow gives a
	// recorded activity or local activity other arguments than history has, as
	// after a field of the workflow's input was renamed. Empty is
	// ChangedArgumentsBlock. A changed signal to another workflow always fails
	// the workflow task.
	ChangedArguments ChangedArgumentsMode
	Logger           *slog.Logger
	// Metrics is configured independently for the worker. Leave the interface
	// nil to disable observations. A typed nil still implements the interface.
	Metrics metrics.Recorder
	// StartWorkflowTrace enables trace context for ordinary workflow claims.
	// The callback may return a function to end the trace after the task is
	// processed. Both callbacks run synchronously and should return promptly.
	//
	// Experimental: built-in task spans and interceptors may replace this
	// hook in a v1 minor release.
	StartWorkflowTrace func(context.Context, WorkflowTrace) func()

	// Interceptors wrap each workflow task and activity attempt, outermost
	// first (see Interceptor). The otel module's NewTracingInterceptor adds
	// the shared durable.workflow.task and durable.activity.attempt spans.
	Interceptors []Interceptor

	// PayloadCodec opens protected inputs and seals new business payloads.
	// Its zero value uses ordinary Avro. With a Protector, Namespace must
	// use the exact spelling returned by the Server.
	PayloadCodec payload.Codec

	// AvroJSON opts the worker in to Avro JSON payloads (server#1598), for
	// its writes and its reads. It defaults to false, which keeps every
	// payload binary Avro. A PayloadCodec with a Protector turns it off.
	//
	// Writes: activity results, failure details and binary heartbeat details
	// envelopes, workflow-task completion commands and query results are
	// sent as {"codec":"avro-json","value":…} while GET /api/cluster/info
	// advertises the Server's activity-worker or workflow-worker input
	// switch. The worker reads discovery for this at most once a minute. A
	// 422 unsupported_payload_codec is resent once as binary under the same
	// lease, and that route stays binary until the next discovery read.
	//
	// Reads: a worker with workflows registers
	// avro_json_workflow_task_responses_v2 when the Server advertises it in
	// worker_protocol.server_capabilities, and keeps using it only when the
	// registration reply confirms it. A worker with activities registers
	// avro_json_activity_arguments_v2 on the same terms, and its activity
	// polls then carry the registration token. Every Avro JSON payload in an
	// answer is converted back to binary with each map's entries in the order
	// they arrive, which is the stored frame byte for byte, so workflow code,
	// activities, replay and history checks see exactly what a binary worker
	// sees.
	// Strict JSON-only mode is not exposed: SDK workers fall back to
	// binary.
	AvroJSON bool

	// OffloadLargePayloads opts in to external payload storage for the
	// worker's unprotected results (#287), as a PayloadCodec with a
	// Protector already does for protected ones. It defaults to false.
	// When true, an activity result or a workflow result is uploaded and
	// sent as a reference when its encoded blob is larger than the
	// namespace's threshold_bytes or its request would exceed
	// limits.max_payload_bytes. The worker reads the policy once, at
	// registration, and offloads only while the namespace's storage is
	// available. Update and side-effect results are offloaded the same way.
	// Command arguments and query results stay inline.
	OffloadLargePayloads bool

	// LocalActivities lets workflows on this worker call
	// workflow.CallLocalActivity (sdk-go#290). The worker then runs a local
	// activity's attempts inline in the workflow task, renewing the task's
	// lease, and records the outcome with the task. It defaults to false,
	// and a local call then fails its workflow task. It can't be combined with
	// a payload Protector: a protected
	// workflow refuses local calls. The activity must be registered on this
	// worker.
	//
	// Local activities also run inside cancellation scopes and Parallel
	// branches. The Server admits each of those attempts before its callback
	// runs.
	LocalActivities bool

	// StickyExecution turns on the sticky history cache (sdk-go#293). It
	// defaults to false. After each workflow task the worker keeps the run's history
	// in process memory and reports how far it reaches. The Server then
	// sends the run's next task to this worker with only the newer events,
	// and the worker replays the cached events and the new ones from the
	// start, as it replays any task.
	//
	// The worker reads the whole history again whenever the cached events
	// don't end exactly where the new ones start, when the Server replays
	// the run cold because another worker took it or the claim expired,
	// and after the run's entry was evicted. A run's entry is dropped when
	// the run closes, when a task does not complete, and when the worker
	// stops. Workflow code must not rely on the cache: it holds history,
	// not workflow state.
	StickyExecution bool
	// StickyCacheSize is the most runs the sticky cache keeps, least
	// recently used first out. Zero uses 100, Native's default capacity. The
	// cache also keeps at most 16 MiB of history in total. It is ignored
	// unless StickyExecution is set.
	StickyCacheSize int

	// WorkerSessions opts the worker in to worker sessions (sdk-go#294),
	// which run a series of activities on one worker (see
	// workflow.WorkerSessionOptions). It defaults to false. Set it on the workflow worker that schedules session
	// activities, since Native accepts them only from a worker that declares
	// sessions, and on the activity workers that run them.
	//
	// An activity worker holds each session it is admitted to, and renews
	// its lease at half its length, until the session is closed, its TTL
	// passes, or the Server says another worker holds it. A worker that
	// stops (Run returns, or Registration.Deregister) closes the sessions
	// it holds before it deregisters. A closed session ID can't be used
	// again. An activity closes its own session with CloseWorkerSession.
	WorkerSessions bool
	// MaxConcurrentWorkerSessions is the most sessions the worker holds at
	// once. Zero uses 10, Native's default. The Server admits no activity
	// that would open one more.
	MaxConcurrentWorkerSessions int
	// SessionCapabilities are what this worker offers sessions, such as
	// "gpu:l4" or "fs:/mnt/models". A session's Requirements must all be
	// listed for the worker to hold it. Each is 1 to 255 bytes of UTF-8,
	// and can't be one of the protocol capability names the worker
	// declares itself. They are ignored unless WorkerSessions is set.
	SessionCapabilities []string
}

// Registration holds the Server's fence for one worker incarnation.
type Registration struct {
	http     *transport.HTTP
	pollHTTP *transport.HTTP
	// refusedTokenTimeout is Config.RefusedTokenTimeout.
	refusedTokenTimeout time.Duration
	// stopping ends when Run begins to stop.
	stopping context.Context //nolint:containedctx // Reports outlive the poll context but follow its end.
	// lost holds the outcomes that the Server never took from a stopping worker.
	lost lostOutcomes
	// link is the running worker's.
	link *serverLink
	// followsToken is set once Run rides out a refused token.
	followsToken    bool
	workerID        string
	taskQueue       string
	pollTimeout     *int
	heartbeatEvery  time.Duration
	token           string
	activities      map[string]registeredHandler[context.Context]
	workflows       map[string]registeredHandler[workflow.Context]
	queries         map[string]map[string]registeredHandler[workflow.ReadOnlyContext]
	signals         map[string]map[string]registeredHandler[workflow.Context]
	updates         map[string]map[string]registeredHandler[workflow.Context]
	validators      map[string]map[string]registeredHandler[workflow.ReadOnlyContext]
	stagedPatches   bool
	patchIDs        map[string]struct{}
	metrics         metrics.Recorder
	payloadLimits   workerPayloadLimits
	payloadCodec    payload.Codec
	reasonLeftOut   sync.Once
	detailsLeftOut  sync.Once
	progressLeftOut sync.Once
	namespace       string
	externalPayload transport.ExternalPayloadTransport
	payloadStorage  transport.ExternalPayloadNamespace
	// offloadResults extends result offload to unprotected payloads.
	// Protected results are always eligible; see offloadsResults.
	offloadResults bool
	// localActivities runs workflow.CallLocalActivity inline.
	localActivities bool
	// sessions are the worker sessions this registration holds, with
	// Config.WorkerSessions, and nil otherwise.
	sessions *workerSessions
	// sticky is the sticky history cache with Config.StickyExecution, and nil
	// otherwise.
	// stickyBuild is the build identity in its keys and claims.
	sticky      *stickyHistoryCache
	stickyBuild string
	// avroJSONArguments is set when the reply also confirmed Avro JSON
	// activity arguments; activity polls then carry the registration token.
	avroJSONArguments bool
	failureCauses     failure.Bounds
	activitySlot      chan struct{}
	workflowSlot      chan struct{}
	activityPoll      chan struct{}
	workflowPoll      chan struct{}
	// The IDs of each family's open poll, guarded by its poll or slot channel.
	activityPollRequest, workflowPollRequest, queryPollRequest, validationPollRequest pollRequest
	querySlot                                                                         chan struct{}
	closing                                                                           atomic.Bool
	activityBusy                                                                      atomic.Int32
	workflowBusy                                                                      atomic.Int32
	queryBusy                                                                         atomic.Bool
	activityRetired                                                                   atomic.Bool
	workflowRetired                                                                   atomic.Int32
	queryRetired                                                                      bool
	warningAfter                                                                      time.Duration
	changedArguments                                                                  ChangedArgumentsMode
	warnedArguments                                                                   warnedArguments
	logger                                                                            *slog.Logger
	workflowTrace                                                                     func(context.Context, WorkflowTrace) func()
	interceptors                                                                      []Interceptor
	activityTrace                                                                     bool
	traceCapability                                                                   tracewire.Capability

	// superseded says that the Server has given up this registration.
	superseded atomic.Bool

	validationSlot    chan struct{}
	validationRetired bool
	protectedSignals  bool
	protectedUpdates  bool

	protectedQueries     bool
	workflowFingerprints map[string]string
}

// activityFailureCauses is the v1 cause list bound this registration's
// activity reports use. Only the registration response's descriptor enables
// it, and payload protection keeps cause messages out of history.
func activityFailureCauses(activitySlots int, protected bool, descriptor json.RawMessage) failure.Bounds {
	if activitySlots == 0 || protected {
		return failure.Bounds{}
	}
	return failure.ParseBounds(descriptor)
}

type capabilityDeclaration struct {
	Supported bool `json:"supported"`
	// MinimumProtocolVersion is set on every entry but
	// parallel_group_policies, which Native requires to hold exactly
	// supported, version and policies.
	MinimumProtocolVersion string    `json:"minimum_protocol_version,omitempty"`
	Version                int       `json:"version,omitempty"`
	Policies               *[]string `json:"policies,omitempty"`
}

// Register sends the workflow and activity registry to the Server under protocol 1.20.
func Register(ctx context.Context, registry *Registry, config Config) (*Registration, error) {
	const operation = "register worker"
	declaration, err := registry.declaration()
	if err != nil {
		return nil, err
	}
	config.WorkerID = names.TrimWire(config.WorkerID)
	config.TaskQueue = names.TrimWire(config.TaskQueue)
	if !names.Valid(config.WorkerID) || !names.Valid(config.TaskQueue) {
		return nil, errors.New("worker ID and task queue must be UTF-8 names of 1 to 255 bytes")
	}
	if config.BuildID != "" {
		config.BuildID = names.TrimWire(config.BuildID)
		if !names.Valid(config.BuildID) {
			return nil, errors.New("worker build ID must be a UTF-8 name of 1 to 255 bytes")
		}
	}
	patchIDs := make(map[string]struct{}, len(config.SupportedPatchIDs))
	for _, id := range config.SupportedPatchIDs {
		_, duplicate := patchIDs[id]
		if !validStagedPatchID(id) || duplicate {
			return nil, errors.New("supported patch IDs must be unique nonempty IDs without surrounding whitespace or NUL characters")
		}
		patchIDs[id] = struct{}{}
	}
	if !config.ChangedArguments.valid() {
		return nil, errors.New(`worker ChangedArguments must be "block", "warn" or "off"`)
	}
	if config.MaxConcurrentWorkflowTasks < 0 || config.MaxConcurrentActivityTasks < 0 {
		return nil, errors.New("worker task concurrency cannot be negative")
	}
	if config.StickyCacheSize < 0 {
		return nil, errors.New("sticky cache size cannot be negative")
	}
	sessionLimit := config.MaxConcurrentWorkerSessions
	if sessionLimit < 0 {
		return nil, errors.New("worker session concurrency cannot be negative")
	}
	if sessionLimit == 0 {
		sessionLimit = defaultWorkerSessions
	}
	var sessionCapabilities []string
	if config.WorkerSessions {
		for _, capability := range config.SessionCapabilities {
			if !validSessionCapability(capability) {
				return nil, fmt.Errorf("worker session capability %q must be a 1–255 byte UTF-8 name without surrounding space, and not a protocol capability", capability)
			}
			if !slices.Contains(sessionCapabilities, capability) {
				sessionCapabilities = append(sessionCapabilities, capability)
			}
		}
	}
	var pollTimeout *int
	if timeout := config.PollTimeout; timeout != 0 {
		if timeout > time.Minute || (timeout > 0 && timeout%time.Second != 0) {
			return nil, errors.New("worker poll timeout must be whole seconds up to one minute")
		}
		seconds := max(0, int(timeout/time.Second))
		pollTimeout = &seconds
	}
	if config.WorkflowWarningAfter < 0 {
		return nil, errors.New("workflow warning threshold cannot be negative")
	}
	warningAfter := config.WorkflowWarningAfter
	if warningAfter == 0 {
		warningAfter = 5 * time.Second
	}
	if config.WorkflowDebugger {
		warningAfter = 0
	}
	logger := config.Logger
	if logger == nil {
		logger = slog.Default()
	}

	httpClient, err := transport.New(transport.Config{
		Endpoint:   config.Endpoint,
		Namespace:  config.Namespace,
		Token:      config.Token,
		HTTPClient: config.HTTPClient,
		Logger:     logger,
		Metrics:    config.Metrics,
		Plane:      "worker",
		AvroJSON:   config.AvroJSON && config.PayloadCodec.Protector == nil,
	})
	if err != nil {
		return nil, err
	}
	// Everything else that this SDK needs is part of every Server since
	// minimumServerVersion. These parts depend on the Server's settings.
	var discovery struct {
		Version        string                             `json:"version"`
		Limits         workerPayloadLimits                `json:"limits"`
		Namespace      transport.ExternalPayloadNamespace `json:"namespace"`
		WorkerProtocol struct {
			ServerCapabilities struct {
				Observability     json.RawMessage                    `json:"observability_context"`
				ExternalPayload   transport.ExternalPayloadTransport `json:"runtime_external_payload_transport"`
				AvroJSONResponses json.RawMessage                    `json:"avro_json_workflow_task_responses_v2"`
				AvroJSONArguments json.RawMessage                    `json:"avro_json_activity_arguments_v2"`
			} `json:"server_capabilities"`
		} `json:"worker_protocol"`
	}
	if err := httpClient.Request(ctx, "discover worker protocol", http.MethodGet, "/api/cluster/info", "", "", nil, &discovery); err != nil {
		return nil, err
	}
	if err := checkServerVersion(httpClient.Endpoint(), discovery.Version); err != nil {
		return nil, err
	}
	offered := discovery.WorkerProtocol.ServerCapabilities
	protected := config.PayloadCodec.Protector != nil
	protectedSignals := protected && len(declaration.SignalHandlers) != 0
	protectedUpdates := protected && len(declaration.UpdateHandlers) != 0
	protectedQueries := protected && len(declaration.QueryHandlers) != 0
	localActivities := config.LocalActivities && len(declaration.Workflows) != 0

	querySlot := make(chan struct{}, 1)
	workflowCapacity, activityCapacity := config.MaxConcurrentWorkflowTasks, config.MaxConcurrentActivityTasks
	if workflowCapacity == 0 {
		workflowCapacity = defaultTaskSlots
	}
	if activityCapacity == 0 {
		activityCapacity = defaultTaskSlots
	}
	activitySlots := 0
	if len(declaration.Activities) != 0 {
		activitySlots = activityCapacity
	}
	workflowSlots := 0
	if len(declaration.Workflows) != 0 {
		workflowSlots = workflowCapacity
	}
	request := struct {
		WorkerID               string                           `json:"worker_id"`
		TaskQueue              string                           `json:"task_queue"`
		Runtime                string                           `json:"runtime"`
		SDKVersion             string                           `json:"sdk_version"`
		BuildID                string                           `json:"build_id,omitempty"`
		Capabilities           []string                         `json:"capabilities,omitempty"`
		SupportedWorkflows     []string                         `json:"supported_workflow_types"`
		SupportedActivities    []string                         `json:"supported_activity_types"`
		DefinitionFingerprints map[string]string                `json:"workflow_definition_fingerprints,omitempty"`
		WorkflowSlots          int                              `json:"max_concurrent_workflow_tasks"`
		ActivitySlots          int                              `json:"max_concurrent_activity_tasks"`
		QuerySlots             int                              `json:"max_concurrent_query_tasks,omitempty"`
		WorkflowCommands       map[string]commandContract       `json:"workflow_command_contracts,omitempty"`
		CapabilityManifest     map[string]capabilityDeclaration `json:"capability_manifest"`
		SupportedPatchIDs      *[]string                        `json:"supported_patch_ids,omitempty"`
		WorkerSessions         int                              `json:"max_concurrent_worker_sessions,omitempty"`
	}{
		WorkerID:               config.WorkerID,
		TaskQueue:              config.TaskQueue,
		Runtime:                "go",
		SDKVersion:             sdkVersion(),
		BuildID:                config.BuildID,
		SupportedWorkflows:     declaration.Workflows,
		SupportedActivities:    declaration.Activities,
		DefinitionFingerprints: declaration.DefinitionFingerprints,
		WorkflowSlots:          workflowSlots,
		ActivitySlots:          activitySlots,
		WorkflowCommands:       declaration.Commands,
		CapabilityManifest: map[string]capabilityDeclaration{
			"local_activities": {Supported: localActivities, MinimumProtocolVersion: "1.18"},
			"worker_sessions":  {Supported: config.WorkerSessions, MinimumProtocolVersion: "1.18"},
			"sticky_execution": {MinimumProtocolVersion: "1.18"},
		},
	}
	if localActivities {
		request.Capabilities = append(request.Capabilities, "local_activities")
	}
	if config.WorkerSessions {
		request.Capabilities = append(request.Capabilities, workerSessionsCapability)
		request.Capabilities = append(request.Capabilities, sessionCapabilities...)
		request.WorkerSessions = sessionLimit
	}
	offerSticky := config.StickyExecution && workflowSlots > 0
	if offerSticky {
		request.Capabilities = append(request.Capabilities, stickyCapability, stickySuffixCapability)
		request.CapabilityManifest[stickyCapability] = capabilityDeclaration{Supported: true, MinimumProtocolVersion: stickyProtocolFloor}
		request.CapabilityManifest[stickySuffixCapability] = capabilityDeclaration{
			Supported: true, MinimumProtocolVersion: stickyProtocolFloor, Version: 1,
		}
	}
	if len(declaration.QueryHandlers) > 0 {
		request.Capabilities = append(request.Capabilities, "query_tasks")
		request.QuerySlots = cap(querySlot)
	}
	if protectedQueries {
		request.Capabilities = append(request.Capabilities, protectedQueryCapability)
	}
	if len(declaration.UpdateHandlers) > 0 {
		request.Capabilities = append(request.Capabilities, "workflow_updates", "condition_wait_update_settlement")
	}
	if protectedSignals || protectedUpdates || len(declaration.UpdateValidators) > 0 {
		request.Capabilities = append(request.Capabilities, "update_validation_tasks")
	}
	if protectedUpdates {
		request.Capabilities = append(request.Capabilities, protectedUpdateCapability)
	}
	if protectedSignals {
		request.Capabilities = append(request.Capabilities, protectedSignalCapability)
	}
	for workflow, declaration := range request.WorkflowCommands {
		if protectedSignals {
			for _, name := range declaration.Signals {
				declaration.SignalContracts = append(declaration.SignalContracts, goSignalContract(name))
			}
		}
		// Every query gets a contract. The Server treats a workflow whose
		// declared queries lack contracts as having no durable contract, and
		// then admits its updates without running their validators.
		for _, name := range declaration.Queries {
			if protectedQueries {
				declaration.QueryContracts = append(declaration.QueryContracts, goQueryContract(name))
			} else {
				declaration.QueryContracts = append(declaration.QueryContracts, goOpenQueryContract(name))
			}
		}
		request.WorkflowCommands[workflow] = declaration
	}
	if len(declaration.DefinitionFingerprints) != 0 {
		request.Capabilities = append(request.Capabilities, "workflow_entry_arguments_validation")
	}
	if workflowSlots > 0 || activitySlots > 0 {
		request.Capabilities = append(request.Capabilities, "cooperative_cancellation")
	}
	// Timeout cleanup and a service call's cancellation arrive as a
	// cooperative cancellation. The Server admits a start with
	// timeout_cleanup_seconds only when a live worker on its queue declares
	// it, and offers the other one only to a worker that declares it.
	if workflowSlots > 0 {
		request.Capabilities = append(request.Capabilities, timeoutCleanupCapability, nexusCancellationCapability)
		request.CapabilityManifest[timeoutCleanupCapability] = capabilityDeclaration{
			Supported: true, MinimumProtocolVersion: protocolVersion, Version: timeoutCleanupVersion,
		}
	}
	// The Server admits each attempt of a local activity before its callback
	// runs, so it can join a cancellation scope or a parallel group.
	if localActivities {
		for _, capability := range []string{preparedLocalCapability, preparedLocalGroupsCapability, preparedLocalPoliciesCapability} {
			request.Capabilities = append(request.Capabilities, capability)
			request.CapabilityManifest[capability] = capabilityDeclaration{Supported: true, MinimumProtocolVersion: protocolVersion}
		}
	}
	if workflowSlots > 0 {
		// Workflow replay keeps exception.causes on ActivityRetryScheduled
		// and ActivityFailed and presents it as ActivityError.Causes.
		request.Capabilities = append(request.Capabilities, failure.ReaderCapability)
	}
	// Prove lease requests with the registration token: a lease owner and
	// attempt are visible to other workers.
	request.Capabilities = append(request.Capabilities, "lease_registration_token")
	// Ask for Avro JSON workflow-task responses only where the Server
	// advertises them. The worker converts them back to the stored binary
	// frames.
	responsesFlag := avroJSONResponsesFlag(workflowSlots > 0 && httpClient.AvroJSON(),
		offered.AvroJSONResponses)
	if responsesFlag != "" {
		request.Capabilities = append(request.Capabilities, string(responsesFlag))
	}
	// The Server reserves an activity, and the worker admits it before the
	// callback runs, or releases it while stopping. Retries carry the last
	// heartbeat details of earlier attempts.
	if activitySlots > 0 {
		request.Capabilities = append(request.Capabilities, heartbeatResumeCapability, activityDeliveryCapability)
	}
	// Avro JSON activity arguments exist only on provisional deliveries.
	argumentsFlag := avroJSONArgumentsFlag(activitySlots > 0 && httpClient.AvroJSON(),
		offered.AvroJSONArguments)
	if argumentsFlag != "" {
		request.Capabilities = append(request.Capabilities, string(argumentsFlag))
	}
	if workflowSlots > 0 {
		// Native routes a run whose history has such upserts only to workers
		// that declare them. It acknowledges the target build with protocol
		// 1.21, which the worker sends only on the requests that carry one.
		request.Capabilities = append(request.Capabilities, memoUpsertsCapability, typedAttributesCapability, groupPoliciesCapability)
		request.CapabilityManifest[targetBuildCapability] = capabilityDeclaration{Supported: true, MinimumProtocolVersion: targetBuildProtocol}
		request.CapabilityManifest[groupPoliciesCapability] = capabilityDeclaration{
			Supported: true, Version: groupPoliciesVersion, Policies: &groupPolicies,
		}
		for _, capability := range []string{workflowTurnsCapability, flagReaderCapability, childTurnInputCapability, outcomeInputCapability} {
			request.CapabilityManifest[capability] = capabilityDeclaration{Supported: true, MinimumProtocolVersion: workflowTurnsProtocol}
		}
		// The payloads of message streams are unprotected.
		if !protected {
			request.Capabilities = append(request.Capabilities, messageStreamsCapability)
		}
	}
	stagedPatches := workflowSlots > 0 && config.SupportedPatchIDs != nil
	if stagedPatches {
		request.CapabilityManifest[stagedPatchesCapability] = capabilityDeclaration{Supported: true, MinimumProtocolVersion: workflowTurnsProtocol}
		request.SupportedPatchIDs = &config.SupportedPatchIDs
	}
	var response struct {
		Registered         bool     `json:"registered"`
		WorkerID           string   `json:"worker_id"`
		Namespace          string   `json:"namespace"`
		TaskQueue          string   `json:"task_queue"`
		Runtime            string   `json:"runtime"`
		Token              string   `json:"registration_token"`
		Capabilities       []string `json:"capabilities"`
		HeartbeatSeconds   int      `json:"heartbeat_interval_seconds"`
		ServerCapabilities struct {
			FailureCauses json.RawMessage `json:"activity_failure_cause_chain"`
			AvroJSON      json.RawMessage `json:"avro_json_workflow_task_responses_v2"`
			Arguments     json.RawMessage `json:"avro_json_activity_arguments_v2"`
		} `json:"server_capabilities"`
	}
	if err := httpClient.Request(ctx, operation, http.MethodPost, "/api/worker/register", protocolHeader, protocolVersion, request, &response); err != nil {
		return nil, err
	}
	if !response.Registered || response.WorkerID != config.WorkerID || response.TaskQueue != config.TaskQueue ||
		!strings.EqualFold(response.Namespace, httpClient.Namespace()) || response.Runtime != "go" || !registrationTokenPattern.MatchString(response.Token) {
		return nil, &transport.Error{Operation: operation, Endpoint: httpClient.Endpoint(), Code: "invalid_registration_receipt"}
	}
	httpClient.SetLeaseRegistrationToken(response.Token)
	// Keep the Avro JSON responses token only when the reply confirms the
	// offered flag with its version. A reply that lists its capabilities
	// must list it.
	if responsesFlag.confirmed(response.ServerCapabilities.AvroJSON, response.Capabilities) {
		httpClient.SetAvroJSONResponseToken(response.Token)
	}
	// An older receipt can omit the cadence. Start a heartbeat only when
	// the registration supplies one within the supported range.
	var heartbeatEvery time.Duration
	if response.HeartbeatSeconds > 0 && response.HeartbeatSeconds <= 3600 {
		heartbeatEvery = time.Duration(response.HeartbeatSeconds) * time.Second
	}

	registered := &Registration{
		http: httpClient, refusedTokenTimeout: config.RefusedTokenTimeout, workerID: response.WorkerID, taskQueue: response.TaskQueue, pollTimeout: pollTimeout, token: response.Token,
		heartbeatEvery: heartbeatEvery,
		activities:     declaration.ActivityHandlers, workflows: declaration.WorkflowHandlers,
		queries:              declaration.QueryHandlers,
		signals:              declaration.SignalHandlers,
		updates:              declaration.UpdateHandlers,
		validators:           declaration.UpdateValidators,
		stagedPatches:        stagedPatches,
		patchIDs:             patchIDs,
		metrics:              config.Metrics,
		payloadLimits:        discovery.Limits,
		payloadCodec:         config.PayloadCodec,
		protectedSignals:     protectedSignals,
		protectedUpdates:     protectedUpdates,
		protectedQueries:     protectedQueries,
		workflowFingerprints: declaration.DefinitionFingerprints,
		namespace:            response.Namespace,
		externalPayload:      offered.ExternalPayload,
		payloadStorage:       discovery.Namespace,
		offloadResults:       config.OffloadLargePayloads,
		localActivities:      localActivities,
		avroJSONArguments:    argumentsFlag.confirmed(response.ServerCapabilities.Arguments, response.Capabilities),
		failureCauses:        activityFailureCauses(activitySlots, protected, response.ServerCapabilities.FailureCauses),
		activitySlot:         make(chan struct{}, activityCapacity), workflowSlot: make(chan struct{}, workflowCapacity),
		activityPoll: make(chan struct{}, 1), workflowPoll: make(chan struct{}, 1),
		querySlot:      querySlot,
		validationSlot: make(chan struct{}, 1),
		warningAfter:   warningAfter, logger: logger, changedArguments: config.ChangedArguments,
	}
	// The Server answers a poll within the wait it asks for, so a poll that
	// takes much longer has lost its connection.
	registered.pollHTTP = httpClient.WithTimeoutIfUnlimited(time.Duration(registered.pollTimeoutSeconds())*time.Second + silentPollBudget)
	if pollTimeout != nil {
		registered.pollHTTP = registered.pollHTTP.WithMinimumTimeout(time.Duration(*pollTimeout)*time.Second + workerPollResponseBudget)
	}
	if config.WorkerSessions {
		registered.sessions = newWorkerSessions(sessionLimit)
	}
	registered.interceptors = slices.Clone(config.Interceptors)
	if offerSticky {
		size := config.StickyCacheSize
		if size == 0 {
			size = defaultStickyCacheSize
		}
		registered.stickyBuild = config.BuildID
		if registered.stickyBuild == "" {
			// Native checks an unversioned worker's claims against its SDK version.
			registered.stickyBuild = sdkVersion()
		}
		registered.sticky = newStickyHistoryCache(size, registered.observeSticky)
	}
	var capability tracewire.Capability
	if json.Unmarshal(offered.Observability, &capability) == nil {
		if config.StartWorkflowTrace != nil && workflowSlots > 0 && capability.SupportsWorkflowClaims() {
			registered.workflowTrace = config.StartWorkflowTrace
		}
		registered.activityTrace = activitySlots > 0 && capability.SupportsActivityClaims()
		registered.traceCapability = capability
	}
	var registrationErr error
	if protected && response.Namespace != httpClient.Namespace() {
		registrationErr = httpClient.WrapError(operation, "protected_payload_namespace_mismatch", nil)
	} else if config.OnRegistered != nil {
		names := HandlerTypes{Workflows: declaration.Workflows, Activities: declaration.Activities}
		registrationErr = notifyRegistration(config.OnRegistered, names)
	}
	if registrationErr != nil {
		closeContext, cancel := context.WithTimeout(context.WithoutCancel(ctx), workerDeregisterBudget)
		defer cancel()
		return nil, errors.Join(registrationErr, registered.Deregister(closeContext))
	}
	return registered, nil
}

func notifyRegistration(callback func(HandlerTypes), names HandlerTypes) (err error) {
	defer func() {
		if recover() != nil {
			err = errors.New("worker registration callback panicked")
		}
	}()
	callback(names)
	return nil
}

func (r *Registration) pollTransport() *transport.HTTP {
	if r.pollHTTP == nil {
		return r.http
	}
	return r.pollHTTP
}

func (r *Registration) pollTimeoutSeconds() int {
	if r.pollTimeout == nil {
		return 1
	}
	return *r.pollTimeout
}

// WorkerID returns the registered worker identity.
func (r *Registration) WorkerID() string {
	if r == nil {
		return ""
	}
	return r.workerID
}

// Deregister releases this incarnation's leases. Retrying uses the same fence.
func (r *Registration) Deregister(ctx context.Context) error {
	const operation = "deregister worker"
	if r == nil || r.http == nil || r.workflowSlot == nil || r.activitySlot == nil || r.querySlot == nil {
		return errors.New("worker is not registered")
	}
	r.closing.Store(true)
	for _, slots := range []chan struct{}{r.workflowSlot, r.activitySlot} {
		for range cap(slots) {
			if err := enterSlot(ctx, slots); err != nil {
				return err
			}
			defer func() { <-slots }()
		}
	}
	if r.sticky != nil {
		// No workflow task runs now, and a stopping worker keeps no history.
		r.sticky.clear("worker_shutdown")
	}
	if err := enterSlot(ctx, r.querySlot); err != nil {
		return err
	}
	defer func() { <-r.querySlot }()
	if r.validationSlot != nil {
		if err := enterSlot(ctx, r.validationSlot); err != nil {
			return err
		}
		defer func() { <-r.validationSlot }()
	}
	// No activity runs now. Close the sessions this worker holds, as
	// Native asks of a planned shutdown, so no activity waits for a holder
	// that has gone.
	r.closeWorkerSessions(ctx)
	path := "/api/worker/registrations/" + url.PathEscape(r.workerID) + "/deregister"
	body := struct {
		Token string `json:"registration_token"`
	}{Token: r.token}
	var response struct {
		WorkerID  string `json:"worker_id"`
		Outcome   string `json:"outcome"`
		Token     string `json:"registration_token"`
		Recovered *int   `json:"recovered_workflow_task_count"`
	}
	if err := r.http.Request(ctx, operation, http.MethodPost, path, protocolHeader, protocolVersion, body, &response); err != nil {
		return err
	}
	if response.WorkerID != r.workerID || response.Outcome != "deregistered" || response.Token != r.token ||
		response.Recovered == nil || *response.Recovered < 0 {
		return &transport.Error{Operation: operation, Endpoint: r.http.Endpoint(), Code: "invalid_deregistration_receipt"}
	}
	return nil
}

func enterSlot(ctx context.Context, slot chan struct{}) error {
	if slot == nil {
		return errors.New("worker is not registered")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	select {
	case slot <- struct{}{}:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}
