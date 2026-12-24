package tracewire

import (
	"encoding/json"
	"slices"
	"strings"

	"go.durable-workflow.com/sdk/tracecontext"
)

const schema = "durable-workflow.trace-context"

const (
	PollHeader = "x-durable-workflow-observability-context"
	PollValue  = "1"
	linkSchema = "durable-workflow.trace-links"
	maxBytes   = 4096
)

// Envelope carries the trace parent outside workflow business payloads.
type Envelope struct {
	Schema  string            `json:"schema"`
	Version int               `json:"version"`
	Carrier map[string]string `json:"carrier"`
}

// Capability is the advertised carrier profile.
type Capability struct {
	Supported                 bool     `json:"supported"`
	Schema                    string   `json:"schema"`
	Version                   int      `json:"version"`
	MaxContextBytes           int      `json:"max_context_bytes"`
	Operations                []string `json:"operations"`
	CarrierFields             []string `json:"carrier_fields"`
	DispatchSchema            string   `json:"dispatch_schema"`
	ClaimTypes                []string `json:"claim_types"`
	PollHeader                string   `json:"poll_header"`
	PollHeaderValue           string   `json:"poll_header_value"`
	RegistrationTokenRequired bool     `json:"registration_token_required"`
	LinksSchema               string   `json:"links_schema"`
	LinkKinds                 []string `json:"link_kinds"`
	MaxLinks                  int      `json:"max_links"`
	MaxLinksBytes             int      `json:"max_links_bytes"`
}

func (c Capability) supportedVersion() bool {
	return c.Supported && c.Schema == schema && c.Version == 1 && c.MaxContextBytes > 0
}

// ForOperation constructs the minimal envelope when the server supports it.
func (c Capability) ForOperation(operation, parent string) *Envelope {
	if !c.supportedVersion() {
		return nil
	}
	if c.Operations != nil {
		if !slices.Contains(c.Operations, operation) || !slices.Contains(c.CarrierFields, "traceparent") {
			return nil
		}
	} else {
		// The published PHP v1 profile identifies itself by its dispatch
		// schema and supports all four control-plane operations.
		if c.DispatchSchema != "durable-workflow.queue-trace" {
			return nil
		}
		switch operation {
		case "start", "signal", "update", "cancel":
		default:
			return nil
		}
	}
	envelope := &Envelope{Schema: schema, Version: 1, Carrier: map[string]string{"traceparent": parent}}
	data, err := json.Marshal(envelope)
	if err != nil || len(data) > min(maxBytes, c.MaxContextBytes) {
		return nil
	}
	return envelope
}

// SupportsWorkflowClaims checks the Native workflow poll opt-in.
func (c Capability) SupportsWorkflowClaims() bool {
	return c.supportsClaims("workflow")
}

// SupportsActivityClaims checks the Native activity poll opt-in.
func (c Capability) SupportsActivityClaims() bool {
	return c.supportsClaims("activity")
}

func (c Capability) supportsClaims(kind string) bool {
	return c.supportedVersion() && slices.Contains(c.CarrierFields, "traceparent") &&
		slices.Contains(c.ClaimTypes, kind) && strings.EqualFold(c.PollHeader, PollHeader) &&
		c.PollHeaderValue == PollValue && c.RegistrationTokenRequired
}

// Origin returns the valid parent carried by an authorized worker claim.
func (c Capability) Origin(raw json.RawMessage) string {
	if len(raw) > min(maxBytes, c.MaxContextBytes) {
		return ""
	}
	var envelope Envelope
	if json.Unmarshal(raw, &envelope) != nil {
		return ""
	}
	return envelope.parent()
}

// CommandParent returns the parent of the command associated with the claim.
func (c Capability) CommandParent(raw json.RawMessage, namespace, run, task, command string) string {
	if command == "" || c.LinksSchema != linkSchema || !slices.Contains(c.LinkKinds, "command") ||
		c.MaxLinks < 1 || len(raw) > min(maxBytes, c.MaxLinksBytes) {
		return ""
	}
	var envelope struct {
		Schema    string `json:"schema"`
		Version   int    `json:"version"`
		Namespace string `json:"namespace"`
		Run       string `json:"run_id"`
		Task      string `json:"task_id"`
		Links     []struct {
			Kind    string   `json:"kind"`
			Command string   `json:"command_id"`
			Context Envelope `json:"context"`
		} `json:"links"`
	}
	if json.Unmarshal(raw, &envelope) != nil || envelope.Schema != linkSchema || envelope.Version != 1 ||
		!strings.EqualFold(envelope.Namespace, namespace) || envelope.Run != run || envelope.Task != task ||
		len(envelope.Links) != 1 {
		return ""
	}
	link := envelope.Links[0]
	if link.Kind != "command" || link.Command != command {
		return ""
	}
	return link.Context.parent()
}

func (envelope Envelope) parent() string {
	parent := envelope.Carrier["traceparent"]
	if envelope.Schema != schema || envelope.Version != 1 || !tracecontext.ValidTraceParent(parent) {
		return ""
	}
	return parent
}
