package transport

import (
	"context"
	"encoding/json"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/internal/avrojson"
)

// Avro JSON discovery members (server#1598). The ingress members are listed
// under the top-level capabilities of GET /api/cluster/info. The workflow-task
// responses descriptors are listed under worker_protocol.server_capabilities
// and in registration replies.
//
// Version 2 of the responses descriptor (server#1794) promises each map in
// its stored order both ways: the Server stores an Avro JSON map in member
// order and projects it in entry order.
const (
	AvroJSONSignalInput            = "avro_json_signal_input_v1"
	AvroJSONSelectedRunSignalInput = "avro_json_selected_run_signal_input_v1"
	AvroJSONSignalWithStartInput   = "avro_json_signal_with_start_input_v1"
	AvroJSONUpdateInput            = "avro_json_update_input_v1"
	AvroJSONMessageStreamInput     = "avro_json_message_stream_input_v1"
	AvroJSONActivityWorkerInput    = "avro_json_activity_worker_input_v1"
	AvroJSONWorkflowWorkerInput    = "avro_json_workflow_worker_input_v1"
	// AvroJSONWorkflowTaskResponsesV2 is advertised with {"supported": true,
	// "version": 2}.
	AvroJSONWorkflowTaskResponsesV2 = "avro_json_workflow_task_responses_v2"
	// AvroJSONActivityArgumentsV2 requests Avro JSON arguments on provisional
	// activity polls. It is advertised in the same places, with version 2.
	AvroJSONActivityArgumentsV2 = "avro_json_activity_arguments_v2"
)

// AvroJSONDiscoveryTTL is how long the transport trusts the Avro JSON members
// it read from GET /api/cluster/info.
var AvroJSONDiscoveryTTL = time.Minute

// defaultPayloadLimit is the Server's default DW_MAX_PAYLOAD_BYTES, used
// until discovery names one.
const defaultPayloadLimit = 2 << 20

// commandPayloadMembers lists the payload members of each workflow command
// type that the workflow-worker admission (version 1) converts.
var commandPayloadMembers = map[string][]string{
	"complete_workflow":        {"result"},
	"schedule_activity":        {"arguments"},
	"start_child_workflow":     {"arguments"},
	"continue_as_new":          {"arguments"},
	"complete_update":          {"result"},
	"record_side_effect":       {"result"},
	"record_local_activity":    {"arguments", "result"},
	"start_service_operation":  {"request_payload"},
	"upsert_memo":              {"entries"},
	"signal_external_workflow": {"arguments"},
}

const segment = `[^/]+`

var (
	signalPath            = regexp.MustCompile(`^/api/workflows/` + segment + `/signal/` + segment + `$`)
	selectedRunSignalPath = regexp.MustCompile(`^/api/workflows/` + segment + `/runs/` + segment + `/signal/` + segment + `$`)
	signalWithStartPath   = regexp.MustCompile(`^/api/workflows/` + segment + `/signal-with-start/` + segment + `$`)
	updatePath            = regexp.MustCompile(`^/api/workflows/` + segment + `(?:/runs/` + segment + `)?/update/` + segment + `$`)
	messageStreamPath     = regexp.MustCompile(`^/api/workflows/` + segment + `/message-streams/` + segment + `/messages$`)
	activityReportPath    = regexp.MustCompile(`^/api/worker/activity-tasks/` + segment + `/(complete|fail|heartbeat)$`)
	workflowCommandsPath  = regexp.MustCompile(`^/api/worker/workflow-tasks/` + segment + `/(?:complete|cancellation-scopes/checkpoint)$`)
	continuationPath      = regexp.MustCompile(`^/api/worker/activity-tasks/` + segment + `/continuation/complete$`)
	queryCompletePath     = regexp.MustCompile(`^/api/worker/query-tasks/` + segment + `/complete$`)

	// responseTokenPath matches the requests whose answers can carry a
	// workflow task or history, which carry the Avro JSON registration's
	// token (workflow-task responses contract).
	responseTokenPath = regexp.MustCompile(`^/api/worker/(?:(?:workflow|query|update-validation)-tasks/poll` +
		`|workflow-tasks/` + segment + `/(?:history|complete)` +
		`|activity-tasks/` + segment + `/(?:complete|continuation/(?:complete|history)))$`)
)

// step is one member name or array index on the path to a payload.
type step struct {
	key   string
	index int
}

type avroJSONRoute struct {
	member string
	slots  [][]step
	// completion bounds the whole body by the workflow-task completion limit.
	completion bool
}

// routeAvroJSON returns the discovery member that gates a request and the
// payload members it converts. An empty member keeps the request binary.
func routeAvroJSON(method, path string, fields map[string]json.RawMessage) avroJSONRoute {
	if method != http.MethodPost {
		return avroJSONRoute{}
	}
	input := [][]step{{{key: "input"}}}
	switch {
	case signalPath.MatchString(path):
		return keyedRoute(fields, "request_id", AvroJSONSignalInput, input)
	case selectedRunSignalPath.MatchString(path):
		return keyedRoute(fields, "request_id", AvroJSONSelectedRunSignalInput, input)
	case signalWithStartPath.MatchString(path):
		// The start input has no Server gate and stays binary.
		return keyedRoute(fields, "request_id", AvroJSONSignalWithStartInput, [][]step{{{key: "signal_input"}}})
	case updatePath.MatchString(path):
		return keyedRoute(fields, "request_id", AvroJSONUpdateInput, input)
	case messageStreamPath.MatchString(path):
		return keyedRoute(fields, "message_id", AvroJSONMessageStreamInput, input)
	case activityReportPath.MatchString(path):
		slot := map[string][]step{
			"complete":  {{key: "result"}},
			"fail":      {{key: "failure"}, {key: "details"}},
			"heartbeat": {{key: "details"}},
		}[activityReportPath.FindStringSubmatch(path)[1]]
		return avroJSONRoute{member: AvroJSONActivityWorkerInput, slots: [][]step{slot}}
	case workflowCommandsPath.MatchString(path):
		return avroJSONRoute{
			member: AvroJSONWorkflowWorkerInput, completion: true,
			slots: commandSlots(fields["commands"], []step{{key: "commands"}}),
		}
	case continuationPath.MatchString(path):
		var continuation map[string]json.RawMessage
		_ = json.Unmarshal(fields["continuation"], &continuation)
		slots := append([][]step{{{key: "result"}}}, commandSlots(continuation["commands"], []step{{key: "continuation"}, {key: "commands"}})...)
		return avroJSONRoute{member: AvroJSONWorkflowWorkerInput, slots: slots}
	case queryCompletePath.MatchString(path):
		return avroJSONRoute{member: AvroJSONWorkflowWorkerInput, slots: [][]step{{{key: "result_envelope"}}}}
	}
	return avroJSONRoute{}
}

// keyedRoute converts a signal or update only with a request key, and a
// stream append only with a message key, so a retry in either encoding
// returns the original receipt.
func keyedRoute(fields map[string]json.RawMessage, key, member string, slots [][]step) avroJSONRoute {
	var value string
	if json.Unmarshal(fields[key], &value) != nil || value == "" {
		return avroJSONRoute{}
	}
	return avroJSONRoute{member: member, slots: slots}
}

func commandSlots(raw json.RawMessage, prefix []step) [][]step {
	var commands []map[string]json.RawMessage
	if json.Unmarshal(raw, &commands) != nil {
		return nil
	}
	var slots [][]step
	for index, command := range commands {
		var kind string
		if json.Unmarshal(command["type"], &kind) != nil {
			continue
		}
		for _, member := range commandPayloadMembers[kind] {
			slot := append(append([]step{}, prefix...), step{index: index}, step{key: member})
			slots = append(slots, slot)
		}
	}
	return slots
}

// AvroJSONAdvertised reports whether a discovery member is exactly
// {"supported": true, "version": 1}. Anything else means binary.
func AvroJSONAdvertised(raw json.RawMessage) bool {
	return AvroJSONAdvertisedVersion(raw, 1)
}

// AvroJSONAdvertisedVersion reports whether a discovery member is exactly
// {"supported": true, "version": version}.
func AvroJSONAdvertisedVersion(raw json.RawMessage, version int) bool {
	var descriptor struct {
		Supported json.RawMessage `json:"supported"`
		Version   json.RawMessage `json:"version"`
	}
	return json.Unmarshal(raw, &descriptor) == nil && string(descriptor.Supported) == "true" &&
		string(descriptor.Version) == strconv.Itoa(version)
}

// avroJSONState is shared by every copy of one transport.
type avroJSONState struct {
	mu sync.Mutex
	// read is when discovery was last read; zero before the first read.
	read        time.Time
	advertised  map[string]bool
	unavailable map[string]bool
	payload     int
	completion  int
	// responseToken is the registration token the Server confirmed for Avro
	// JSON workflow-task responses.
	responseToken string
}

type avroJSONDiscovery struct {
	Capabilities map[string]json.RawMessage `json:"capabilities"`
	Limits       struct {
		PayloadBytes    json.RawMessage `json:"max_payload_bytes"`
		CompletionBytes json.RawMessage `json:"max_workflow_task_completion_bytes"`
	} `json:"limits"`
}

// stale reports whether discovery needs another read.
func (s *avroJSONState) stale() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.read.IsZero() || time.Since(s.read) >= AvroJSONDiscoveryTTL
}

// remember stores a discovery read and makes every refused member available
// again.
func (s *avroJSONState) remember(discovery avroJSONDiscovery) {
	advertised := map[string]bool{}
	for member, descriptor := range discovery.Capabilities {
		if AvroJSONAdvertised(descriptor) {
			advertised[member] = true
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.read = time.Now()
	s.advertised = advertised
	s.unavailable = nil
	s.payload = positiveLimit(discovery.Limits.PayloadBytes, defaultPayloadLimit)
	s.completion = positiveLimit(discovery.Limits.CompletionBytes, s.payload)
}

func positiveLimit(raw json.RawMessage, fallback int) int {
	limit, err := strconv.Atoi(string(raw))
	if err != nil || limit <= 0 {
		return fallback
	}
	return limit
}

// available returns the payload and body limits when the member is
// advertised and no Server refused it since the last read.
func (s *avroJSONState) available(member string) (payload, completion int, ok bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.advertised[member] || s.unavailable[member] {
		return 0, 0, false
	}
	return s.payload, s.completion, true
}

func (s *avroJSONState) refuse(member string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.unavailable == nil {
		s.unavailable = map[string]bool{}
	}
	s.unavailable[member] = true
}

// SetAvroJSONResponseToken attaches token to the polls, history pages and
// completions whose answers can carry Avro JSON workflow-task responses, or
// stops attaching it when token is empty. Every copy of the transport shares
// it.
func (c *HTTP) SetAvroJSONResponseToken(token string) {
	if c.avroJSON == nil {
		return
	}
	c.avroJSON.mu.Lock()
	defer c.avroJSON.mu.Unlock()
	c.avroJSON.responseToken = token
}

// AvroJSON reports whether this transport was opted in to Avro JSON payloads.
func (c *HTTP) AvroJSON() bool {
	return c.avroJSON != nil
}

func (c *HTTP) withAvroJSONResponseToken(method, path string, data []byte) ([]byte, error) {
	if c.avroJSON == nil || method != http.MethodPost || !responseTokenPath.MatchString(path) {
		return data, nil
	}
	c.avroJSON.mu.Lock()
	token := c.avroJSON.responseToken
	c.avroJSON.mu.Unlock()
	if token == "" {
		return data, nil
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil || fields == nil {
		return data, nil
	}
	if _, present := fields["registration_token"]; present {
		return data, nil
	}
	encoded, err := json.Marshal(token)
	if err != nil {
		return nil, err
	}
	fields["registration_token"] = encoded
	return json.Marshal(fields)
}

// refreshAvroJSONDiscovery reads GET /api/cluster/info when the cached
// members are missing or older than AvroJSONDiscoveryTTL. A failed read is
// remembered as advertising nothing until the next read, unless the request
// context ended.
func (c *HTTP) refreshAvroJSONDiscovery(ctx context.Context) {
	if !c.avroJSON.stale() {
		return
	}
	var discovery avroJSONDiscovery
	err := c.Request(ctx, "discover Avro JSON payloads", http.MethodGet, discoveryPath, "", "", nil, &discovery)
	if err != nil {
		if ctx.Err() != nil {
			return
		}
		discovery = avroJSONDiscovery{}
	}
	c.avroJSON.remember(discovery)
}

// observeDiscovery fills a stale cache from a discovery read made for
// another operation, which saves a request.
func (c *HTTP) observeDiscovery(method, path string, body []byte) {
	if c.avroJSON == nil || method != http.MethodGet || path != discoveryPath || !c.avroJSON.stale() {
		return
	}
	var discovery avroJSONDiscovery
	if json.Unmarshal(body, &discovery) == nil {
		c.avroJSON.remember(discovery)
	}
}

const discoveryPath = "/api/cluster/info"

// avroJSONRequest returns the body to send and the discovery member it was
// converted under, or the binary body and an empty member.
//
// Only an inline {"codec":"avro","blob":…} envelope that decodes to one plain
// Value within the Server's bounds is converted. Protected frames, external
// references and bare strings keep their form. A converted body may exceed
// the Server's limit only where its binary form already did.
func (c *HTTP) avroJSONRequest(ctx context.Context, method, path string, data []byte) ([]byte, string) {
	if c.avroJSON == nil || method != http.MethodPost {
		return data, ""
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(data, &fields) != nil || fields == nil {
		return data, ""
	}
	route := routeAvroJSON(method, path, fields)
	if route.member == "" || len(route.slots) == 0 {
		return data, ""
	}
	c.refreshAvroJSONDiscovery(ctx)
	payloadLimit, completionLimit, ok := c.avroJSON.available(route.member)
	if !ok {
		return data, ""
	}
	converted, count := data, 0
	for _, slot := range route.slots {
		if next, changed := convertSlot(converted, slot, payloadLimit); changed {
			converted, count = next, count+1
		}
	}
	budget := payloadLimit
	if route.completion {
		budget = completionLimit
	}
	if count == 0 || (len(converted) > budget && len(converted) > len(data)) {
		return data, ""
	}
	return converted, route.member
}

// convertSlot replaces the binary envelope at slot with its Avro JSON form.
// It reports false, and returns raw unchanged, when there is nothing to
// convert.
func convertSlot(raw json.RawMessage, slot []step, payloadLimit int) (json.RawMessage, bool) {
	if len(slot) == 0 {
		datum := avroJSONDatum(raw, payloadLimit)
		if datum == nil {
			return raw, false
		}
		return append(append([]byte(`{"codec":"`+avrojson.Codec+`","value":`), datum...), '}'), true
	}
	head, rest := slot[0], slot[1:]
	if head.key == "" {
		var items []json.RawMessage
		if json.Unmarshal(raw, &items) != nil || head.index < 0 || head.index >= len(items) {
			return raw, false
		}
		next, changed := convertSlot(items[head.index], rest, payloadLimit)
		if !changed {
			return raw, false
		}
		items[head.index] = next
		encoded, err := json.Marshal(items)
		return encoded, err == nil
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil || fields == nil {
		return raw, false
	}
	member, present := fields[head.key]
	if !present {
		return raw, false
	}
	next, changed := convertSlot(member, rest, payloadLimit)
	if !changed {
		return raw, false
	}
	fields[head.key] = next
	encoded, err := json.Marshal(fields)
	return encoded, err == nil
}

// avroJSONDatum returns the Avro JSON datum of an exact inline binary
// envelope, or nil to keep it binary: a protected, non-Value or non-finite
// frame, one over the Server's bounds, or a datum longer than the payload
// limit.
func avroJSONDatum(raw json.RawMessage, payloadLimit int) []byte {
	var envelope map[string]json.RawMessage
	if json.Unmarshal(raw, &envelope) != nil || len(envelope) != 2 {
		return nil
	}
	var codec, blob string
	if json.Unmarshal(envelope["codec"], &codec) != nil || codec != avrojson.BinaryCodec ||
		json.Unmarshal(envelope["blob"], &blob) != nil {
		return nil
	}
	datum, err := avrojson.Datum(blob)
	if err != nil || len(datum) > payloadLimit {
		return nil
	}
	return datum
}

// unsupportedPayloadCodec reports whether a 422 refusal means the answering
// instance has the member's switch off. Native answers reason
// unsupported_payload_codec on some routes and a validation_failed whose
// message or errors start with it on others. Either way it wrote nothing,
// so a binary resend is the first write.
func unsupportedPayloadCodec(status int, body []byte) bool {
	if status != http.StatusUnprocessableEntity {
		return false
	}
	var refusal struct {
		Reason           string          `json:"reason"`
		Code             string          `json:"code"`
		Message          json.RawMessage `json:"message"`
		Errors           json.RawMessage `json:"errors"`
		ValidationErrors json.RawMessage `json:"validation_errors"`
	}
	if json.Unmarshal(body, &refusal) != nil {
		return false
	}
	if refusal.Reason == "unsupported_payload_codec" || (refusal.Reason == "" && refusal.Code == "unsupported_payload_codec") {
		return true
	}
	if refusal.Reason != "validation_failed" && (refusal.Reason != "" || refusal.Code != "validation_failed") {
		return false
	}
	messages := []json.RawMessage{refusal.Message}
	for _, members := range []json.RawMessage{refusal.Errors, refusal.ValidationErrors} {
		var byMember map[string]json.RawMessage
		if json.Unmarshal(members, &byMember) != nil {
			continue
		}
		for _, value := range byMember {
			var list []json.RawMessage
			if json.Unmarshal(value, &list) == nil {
				messages = append(messages, list...)
			} else {
				messages = append(messages, value)
			}
		}
	}
	for _, raw := range messages {
		var message string
		if json.Unmarshal(raw, &message) == nil && strings.HasPrefix(message, "unsupported_payload_codec") {
			return true
		}
	}
	return false
}
