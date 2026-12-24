package client

import (
	"context"
	"log/slog"
	"net/http"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/metrics"
	"go.durable-workflow.com/sdk/payload"
)

// Config configures a client for a Server endpoint and namespace.
type Config struct {
	// Endpoint is the Server base URL before the /api path.
	Endpoint string
	// Namespace defaults to "default".
	Namespace string
	// Token authenticates requests in the HTTP Authorization header using Bearer.
	Token string
	// HTTPClient controls transport and redirects. When omitted, redirects
	// are refused. A supplied client's redirect policy applies.
	HTTPClient *http.Client
	// Logger receives request diagnostics at debug level, and a warning when
	// [Handle.Result] waits for a run that no worker can continue. With nil,
	// only the warning is logged, to [slog.Default].
	Logger *slog.Logger
	// Metrics receives shared SDK instruments. Leave the interface nil to disable observations.
	// A typed nil still implements the recorder interface.
	Metrics metrics.Recorder
	// PayloadCodec protects new business payloads and opens recorded values.
	// Its zero value uses ordinary Avro. With a Protector, Namespace must
	// use the exact spelling registered on the Server.
	PayloadCodec payload.Codec
	// AvroJSON opts in to Avro JSON payloads (server#1598). It defaults to
	// false, which keeps every payload binary Avro. When true, the client
	// sends a payload as {"codec":"avro-json","value":…} only in the members
	// a route admits, and only while GET /api/cluster/info advertises that
	// route's Server switch: keyed signals ([SignalWithRequestID] and
	// [PreparedSignal]), updates and the signal input of [SignalWithStart]
	// send their input that way. Start input, query arguments, unkeyed
	// signals, external references and any payload that is not one plain
	// inline Value stay binary. A PayloadCodec with a Protector turns the
	// option off.
	//
	// The client reads discovery for this at most once a minute. If the
	// answering Server refuses the codec with 422 unsupported_payload_codec
	// (a rolling deploy or a rollback), the client resends the same request
	// once as binary, under the same request key, and keeps that route
	// binary until its next discovery read. Strict JSON-only mode is not
	// exposed.
	AvroJSON bool
	// OffloadLargePayloads opts in to automatic external payload storage
	// (#287). It defaults to false, which keeps every input inline. When
	// true, the inputs of [Start], [Client.StartNamed], [Signal],
	// [SignalWithRequestID], [SignalWithStart], [Query] and updates,
	// including [PreparedSignal.Submit] and [PreparedUpdate.Submit], follow
	// the namespace storage policy in GET /api/cluster/info, as the PHP,
	// Python and Rust clients do:
	//
	//   - An encoded input larger than threshold_bytes is uploaded to the
	//     Server's external payload storage and sent as a reference.
	//   - While the request body is still larger than limits.max_payload_bytes,
	//     the largest remaining input is uploaded too.
	//   - The request is refused, before anything is sent, with
	//     external_payload_oversized when one input is larger than the
	//     storage maximum, payload_too_large when the body can't fit, or
	//     external_payload_unavailable when an input must be stored but the
	//     namespace has no available storage. It never falls back to inline.
	//     When storage isn't configured, a body that fits stays inline.
	//
	// The size is that of the encoded blob, after any PayloadCodec
	// protection. The client reads the policy at most once a minute. Keep
	// the setting the same across retries of one keyed command.
	OffloadLargePayloads bool
}

// Client sends control-plane requests for one namespace.
type Client struct {
	http            *transport.HTTP
	payloadCodec    payload.Codec
	offloadLarge    bool
	payloadPolicies *payloadPolicyCache
	warnings        *slog.Logger
}

// New constructs a client without sending a request. Endpoint is the Server
// base URL, before the SDK-owned /api suffix.
func New(config Config) (*Client, error) {
	http, err := transport.New(transport.Config{
		Endpoint: config.Endpoint, Namespace: config.Namespace, Token: config.Token,
		HTTPClient: config.HTTPClient, Logger: config.Logger, Metrics: config.Metrics,
		AvroJSON: config.AvroJSON && config.PayloadCodec.Protector == nil,
	})
	if err != nil {
		return nil, err
	}
	warnings := config.Logger
	if warnings == nil {
		warnings = slog.Default()
	}
	return &Client{
		warnings: warnings,
		http:     http, payloadCodec: config.PayloadCodec, offloadLarge: config.OffloadLargePayloads,
		payloadPolicies: &payloadPolicyCache{now: time.Now},
	}, nil
}

func (c *Client) request(ctx context.Context, operation, method, path string, body, output any) error {
	return clientError(c.http.Request(ctx, operation, method, path, "X-Durable-Workflow-Control-Plane-Version", "2", body, output))
}
