package client

import (
	"context"
	"encoding/json"
	"net/http"
	"time"

	"go.durable-workflow.com/sdk/internal/tracewire"
	"go.durable-workflow.com/sdk/tracecontext"
)

const traceDiscoveryTimeout = 250 * time.Millisecond

// traceContext checks the current server profile only for requests with an
// explicitly supplied parent. Discovery is best effort and does not decide
// whether the workflow operation is submitted.
func (c *Client) traceContext(ctx context.Context, operation string) *tracewire.Envelope {
	parent := tracecontext.TraceParent(ctx)
	if parent == "" {
		return nil
	}
	if deadline, ok := ctx.Deadline(); ok && time.Until(deadline) <= 2*traceDiscoveryTimeout {
		return nil
	}
	discoveryContext, cancel := context.WithTimeout(ctx, traceDiscoveryTimeout)
	defer cancel()
	var discovery struct {
		WorkerProtocol struct {
			ServerCapabilities struct {
				Observability json.RawMessage `json:"observability_context"`
			} `json:"server_capabilities"`
		} `json:"worker_protocol"`
	}
	if err := c.request(discoveryContext, "discover trace context", http.MethodGet, "/api/cluster/info", nil, &discovery); err != nil {
		return nil
	}
	var capability tracewire.Capability
	if json.Unmarshal(discovery.WorkerProtocol.ServerCapabilities.Observability, &capability) != nil {
		return nil
	}
	return capability.ForOperation(operation, parent)
}
