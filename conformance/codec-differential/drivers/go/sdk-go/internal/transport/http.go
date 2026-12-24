// Package transport sends versioned Durable Workflow HTTP requests.
package transport

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	"go.durable-workflow.com/sdk/internal/avrojson"
	"go.durable-workflow.com/sdk/metrics"
)

// Config configures an HTTP client for one endpoint and namespace.
type Config struct {
	Endpoint   string
	Namespace  string
	Token      string
	HTTPClient *http.Client
	Logger     *slog.Logger
	Metrics    metrics.Recorder
	Plane      string
	// AvroJSON opts in to Avro JSON payloads (server#1598). The transport
	// converts the payloads of a request to Avro JSON only on routes whose
	// Server switch discovery advertises, resends once as binary after a
	// 422 unsupported_payload_codec, and converts every Avro JSON envelope in
	// an answer back to canonical binary before the SDK reads it.
	AvroJSON bool
}

// HTTP sends requests for one namespace.
type HTTP struct {
	endpoint    string
	namespace   string
	token       string
	http        *http.Client
	logger      *slog.Logger
	metrics     metrics.Recorder
	metricPlane string
	// leaseToken is the worker's registration token, attached to its lease
	// requests when the server advertises lease_registration_token.
	leaseToken string
	// avroJSON is nil unless the transport was opted in to Avro JSON. Copies
	// of the transport share it.
	avroJSON *avroJSONState
	// capabilities holds the server capabilities digest that worker-plane
	// requests send (server#1262). Copies of the transport share it.
	capabilities *capabilitiesDigest
	// observeWorkerAnswer sees the status of every answered worker request.
	observeWorkerAnswer func(ctx context.Context, path string, status int)
}

// ObserveWorkerAnswers calls observe with the path and the status of every
// answered worker request of this transport. Set it before the transport is
// shared between goroutines.
func (c *HTTP) ObserveWorkerAnswers(observe func(ctx context.Context, path string, status int)) {
	c.observeWorkerAnswer = observe
}

// leaseRequestPath matches the worker lease requests that prove the lease
// with the owner's registration token.
var leaseRequestPath = regexp.MustCompile(`^/api/worker/(?:workflow|activity|query|update-validation)-tasks/[^/]+/` +
	`(?:complete|fail|heartbeat|history|deliver-cancellation|cancellation-scopes/(?:open|prepare|deliver|checkpoint)` +
	`|local-activities/(?:checkpoint|checkpoint-group|prepare|recover)` +
	`|local-activities/[^/]+/(?:control|heartbeat|outcome|acknowledge-cancellation)` +
	`|renew-lease|acknowledge-cancellation|continuation/(?:history|complete)|approve|reject)$`)

// workerHeartbeatPath is the fleet heartbeat, which proves the worker's
// registration with the same token.
const workerHeartbeatPath = "/api/worker/heartbeat"

// SetLeaseRegistrationToken attaches token to every later lease request this
// client sends, or stops attaching one when token is empty. A lease owner and
// attempt are visible to other workers; the token proves the request comes
// from the registration that holds the lease.
func (c *HTTP) SetLeaseRegistrationToken(token string) {
	c.leaseToken = token
}

// withLeaseCredential adds registration_token to a lease request or fleet
// heartbeat body that does not already carry one.
func (c *HTTP) withLeaseCredential(method, path string, data []byte) ([]byte, error) {
	if c.leaseToken == "" || method != http.MethodPost || (!leaseRequestPath.MatchString(path) && path != workerHeartbeatPath) {
		return data, nil
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil || fields == nil {
		return data, nil
	}
	if _, present := fields["registration_token"]; present {
		return data, nil
	}
	token, err := json.Marshal(c.leaseToken)
	if err != nil {
		return nil, err
	}
	fields["registration_token"] = token
	return json.Marshal(fields)
}

// New constructs a client without sending a request. Endpoint is the Server
// base URL, before the SDK-owned /api suffix.
func New(config Config) (*HTTP, error) {
	endpoint, err := url.Parse(config.Endpoint)
	if err != nil || (endpoint.Scheme != "http" && endpoint.Scheme != "https") ||
		endpoint.Hostname() == "" || endpoint.User != nil ||
		endpoint.RawQuery != "" || endpoint.ForceQuery || endpoint.Fragment != "" {
		return nil, errors.New("Durable Workflow endpoint must be an HTTP or HTTPS base URL")
	}
	if strings.HasSuffix(strings.TrimRight(endpoint.Path, "/"), "/api") {
		return nil, errors.New("Durable Workflow endpoint must omit the SDK-owned /api suffix")
	}
	if config.Namespace == "" {
		config.Namespace = "default"
	}
	if config.Plane == "" {
		config.Plane = "control"
	}
	if config.HTTPClient == nil {
		config.HTTPClient = &http.Client{
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		}
	}
	transport := &HTTP{
		endpoint:     strings.TrimRight(endpoint.String(), "/"),
		namespace:    config.Namespace,
		token:        config.Token,
		http:         config.HTTPClient,
		logger:       config.Logger,
		metrics:      config.Metrics,
		metricPlane:  config.Plane,
		capabilities: &capabilitiesDigest{},
	}
	if config.AvroJSON {
		transport.avroJSON = &avroJSONState{}
	}
	return transport, nil
}

// Error reports a failed HTTP request. Code is the server's reason
// when one is available. StatusCode is zero when the Server sent no response.
type Error struct {
	// Operation is the request operation that failed.
	Operation string
	// Endpoint is the configured Server base URL.
	Endpoint string
	// Code is the server's reason or a stable SDK code.
	Code string
	// StatusCode holds the HTTP status when available.
	StatusCode int
	// RetryAfterSeconds carries the Server's minimum retry delay when supplied.
	RetryAfterSeconds int
	// Detail says why a request got no answer, such as a refused connection,
	// or which SDK release the Server asks for.
	Detail    string
	retryable *bool
	cause     error
	// unanswered keeps the answer of Unanswered when the cause is dropped.
	unanswered bool
}

// Unanswered reports whether the Server didn't answer the request, or
// answered that it can't right now.
func (err *Error) Unanswered() bool {
	switch err.StatusCode {
	case http.StatusTooManyRequests, http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout:
		return true
	}
	var certificate *tls.CertificateVerificationError
	return err.unanswered || err.Code == "response_read_failed" ||
		err.Code == "request_failed" && err.StatusCode == 0 && err.cause != nil &&
			!errors.Is(err.cause, context.Canceled) && !errors.As(err.cause, &certificate)
}

// Retryable returns the refusal's retryable member, and whether the Server
// sent one.
func (err *Error) Retryable() (retryable, stated bool) {
	if err.retryable == nil {
		return false, false
	}
	return *err.retryable, true
}

func (err *Error) Error() string {
	return Describe(err.Operation, err.Endpoint, err.Code, err.Detail, err.StatusCode)
}

// Describe renders a failed request with what to do about the codes that a
// first setup runs into.
func Describe(operation, endpoint, code, detail string, status int) string {
	text := fmt.Sprintf("%s at %s: ", operation, endpoint)
	if status != 0 {
		text += fmt.Sprintf("HTTP %d (%s)", status, code)
	} else {
		text += code
	}
	if detail != "" {
		text += ": " + detail
	}
	switch {
	case status == http.StatusUnauthorized:
		text += ": the token is missing or wrong"
	case code == "instance_already_started":
		text += ": a run with this workflow ID exists; use another ID, or client.DuplicatePolicyUseExisting to join an open run"
	case code == "request_failed" && status == 0:
		text += "; is the Server running there?"
	}
	return text
}

// failureDetail names a network failure. It leaves out other causes, because
// an application's own HTTP transport can put anything into its errors.
func failureDetail(err error) string {
	var (
		network     *net.OpError
		lookup      *net.DNSError
		certificate *tls.CertificateVerificationError
	)
	switch {
	case errors.Is(err, context.Canceled):
		return ""
	case errors.Is(err, context.DeadlineExceeded):
		return "no answer in time"
	case errors.As(err, &lookup):
		return lookup.Error()
	case errors.As(err, &network):
		return network.Error()
	case errors.As(err, &certificate):
		return certificate.Error()
	}
	return ""
}

// Unwrap returns the retained cause.
func (err *Error) Unwrap() error {
	return err.cause
}

// Public converts an Error for an errors.As target declared in a public
// package. The client package installs it, so a worker request failure also
// matches *client.Error.
var Public func(*Error, any) bool

// As lets errors.As match the public client error type.
func (err *Error) As(target any) bool {
	return Public != nil && Public(err, target)
}

// ClientError copies the HTTP failure's SDK fields and context cause. Other
// errors pass through unchanged.
func ClientError(err error) error {
	var request *Error
	if !errors.As(err, &request) {
		return err
	}
	failure := *request
	failure.unanswered = request.Unanswered()
	failure.cause = nil
	switch {
	case errors.Is(request.cause, context.Canceled):
		failure.cause = context.Canceled
	case errors.Is(request.cause, context.DeadlineExceeded):
		failure.cause = context.DeadlineExceeded
	}
	return &failure
}

// Endpoint is the Server base URL.
func (c *HTTP) Endpoint() string {
	return c.endpoint
}

// Namespace is the namespace on each request.
func (c *HTTP) Namespace() string {
	return c.namespace
}

// WithMinimumTimeout returns a transport whose finite HTTP timeout is at least
// minimum. It preserves the original transport's timeout for other requests.
func (c *HTTP) WithMinimumTimeout(minimum time.Duration) *HTTP {
	if c.http.Timeout <= 0 || c.http.Timeout >= minimum {
		return c
	}
	copyClient := *c.http
	copyClient.Timeout = minimum
	copyTransport := *c
	copyTransport.http = &copyClient
	return &copyTransport
}

// WithTimeoutIfUnlimited returns a transport whose requests end after limit
// when its HTTP client sets no timeout of its own.
func (c *HTTP) WithTimeoutIfUnlimited(limit time.Duration) *HTTP {
	if c.http.Timeout > 0 {
		return c
	}
	copyClient := *c.http
	copyClient.Timeout = limit
	copyTransport := *c
	copyTransport.http = &copyClient
	return &copyTransport
}

// WrapError returns a transport error that retains the underlying cause.
func (c *HTTP) WrapError(operation, code string, cause error) *Error {
	return &Error{Operation: operation, Endpoint: c.endpoint, Code: code, cause: cause}
}

// Request sends a JSON request. The caller selects the protocol header and version.
// An output with DecodeRefusal(int, []byte) can receive a bounded JSON refusal
// body before Request returns the transport error.
func (c *HTTP) Request(ctx context.Context, operation, method, path, header, version string, body, output any, extras ...Header) (err error) {
	var status int
	if c.metrics != nil {
		start := time.Now()
		defer func() { c.recordRequest(ctx, method, path, status, time.Since(start), err) }()
	}
	if c.logger != nil && c.logger.Enabled(ctx, slog.LevelDebug) {
		start := time.Now()
		defer func() {
			c.logger.DebugContext(ctx, "Durable Workflow HTTP request",
				"operation", operation, "method", method, "status", status,
				"duration", time.Since(start), "failed", err != nil)
		}()
	}
	var data []byte
	if body != nil {
		if data, err = json.Marshal(body); err != nil {
			return err
		}
		if data, err = c.withLeaseCredential(method, path, data); err != nil {
			return err
		}
		if data, err = c.withAvroJSONResponseToken(method, path, data); err != nil {
			return err
		}
	}
	// Avro JSON is chosen last, from the final binary body, so a resend after
	// a codec refusal is exactly the binary request.
	wire, member := c.avroJSONRequest(ctx, method, path, data)
	var reply answer
	status, reply, err = c.send(ctx, operation, method, path, header, version, wire, body != nil, extras)
	if err != nil {
		return err
	}
	c.discoverCapabilities(method, path, status, reply)
	c.restoreAnswerCapabilities(ctx, operation, status, &reply)
	if member != "" && reply.err == nil && unsupportedPayloadCodec(status, reply.body) {
		// The answering instance has this switch off: a rolling deploy or a
		// rollback after discovery. The refusal wrote nothing, so send the
		// same request once as binary, under the same key or lease. The
		// member stays binary until the next discovery read.
		c.avroJSON.refuse(member)
		if c.logger != nil {
			c.logger.DebugContext(ctx, "Durable Workflow Server refused Avro JSON payloads; resending as binary",
				"operation", operation, "member", member)
		}
		if status, reply, err = c.send(ctx, operation, method, path, header, version, data, body != nil, extras); err != nil {
			return err
		}
		c.restoreAnswerCapabilities(ctx, operation, status, &reply)
	}
	return c.decodeResponse(operation, method, path, status, reply, output)
}

// answer is a bounded response body.
type answer struct {
	body     []byte
	tooLarge bool
	err      error
	// sent is the capabilities pair the request was sent with, or nil when
	// it did not send the digest header.
	sent *capabilitiesPair
	// current is the Server's current digest from the answer's digest
	// header, when the request sent one.
	current string
}

// send sends one request and reads its bounded body.
func (c *HTTP) send(ctx context.Context, operation, method, path, header, version string, data []byte, hasBody bool, extras []Header) (int, answer, error) {
	request, err := c.newRequest(ctx, method, path, bytes.NewReader(data))
	if err != nil {
		return 0, answer{}, &Error{Operation: operation, Endpoint: c.endpoint, Code: "invalid_request", cause: err}
	}
	request.Header.Set("Accept", "application/json")
	if header != "" {
		request.Header.Set(header, version)
	}
	sent := c.captureCapabilities(request, header)
	for _, extra := range extras {
		request.Header.Set(extra.Name, extra.Value)
	}
	if hasBody {
		request.Header.Set("Content-Type", "application/json")
	}

	response, err := c.http.Do(request)
	if err != nil {
		return 0, answer{}, &Error{Operation: operation, Endpoint: c.endpoint, Code: "request_failed", Detail: failureDetail(err), cause: err}
	}
	defer response.Body.Close()
	if c.observeWorkerAnswer != nil && strings.HasPrefix(path, "/api/worker/") {
		c.observeWorkerAnswer(ctx, path, response.StatusCode)
	}
	reply := readAnswer(response)
	reply.sent = sent
	if sent != nil {
		reply.current = response.Header.Get(CapabilitiesDigestHeader)
	}
	return response.StatusCode, reply, nil
}

// readAnswer reads a response body up to the limit for its status.
func readAnswer(response *http.Response) answer {
	limit := maxResponseBytes
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		limit = maxErrorBytes
	}
	body, err := io.ReadAll(io.LimitReader(response.Body, int64(limit)+1))
	return answer{body: body, tooLarge: len(body) > limit, err: err}
}

// Header adds a header to one request.
type Header struct {
	Name  string
	Value string
}

func (c *HTTP) newRequest(ctx context.Context, method, path string, body io.Reader) (*http.Request, error) {
	request, err := http.NewRequestWithContext(ctx, method, c.endpoint+path, body)
	if err != nil {
		return nil, err
	}
	request.Header.Set("X-Namespace", c.namespace)
	if c.token != "" {
		request.Header.Set("Authorization", "Bearer "+c.token)
	}
	return request, nil
}

const (
	maxResponseBytes = 16 << 20
	maxErrorBytes    = 64 << 10
)

func (c *HTTP) decodeResponse(operation, method, path string, status int, reply answer, output any) error {
	refused := status < 200 || status >= 300
	failure := &Error{Operation: operation, Endpoint: c.endpoint, StatusCode: status}
	body := reply.body
	if reply.tooLarge {
		failure.Code = "response_too_large"
		failure.cause = reply.err
		return failure
	}
	if reply.err != nil {
		failure.Code = "response_read_failed"
		failure.cause = reply.err
		return failure
	}
	if refused {
		var refusal struct {
			Reason            string          `json:"reason"`
			Code              string          `json:"code"`
			RetryAfterSeconds json.RawMessage `json:"retry_after_seconds"`
			Retryable         json.RawMessage `json:"retryable"`
			Message           json.RawMessage `json:"message"`
		}
		failure.Code = "request_refused"
		if err := json.Unmarshal(body, &refusal); err == nil {
			var delay int
			if json.Unmarshal(refusal.RetryAfterSeconds, &delay) == nil && delay > 0 {
				failure.RetryAfterSeconds = delay
			}
			_ = json.Unmarshal(refusal.Retryable, &failure.retryable)
			switch {
			case refusal.Reason != "":
				failure.Code = refusal.Reason
			case refusal.Code != "":
				failure.Code = refusal.Code
			}
			if failure.Code == "worker_sdk_too_old" {
				// The Server names the release to upgrade to.
				_ = json.Unmarshal(refusal.Message, &failure.Detail)
			}
			if receiver, ok := output.(interface{ DecodeRefusal(int, []byte) }); ok {
				receiver.DecodeRefusal(status, body)
			}
		} else {
			failure.cause = err
		}
		return failure
	}
	if c.avroJSON != nil {
		if method == http.MethodGet && path == discoveryPath {
			c.observeDiscovery(method, path, body)
		} else {
			// Every Avro JSON payload reaches the SDK as the stored binary, so
			// replay, history checks and payload decoders see binary Avro only.
			normalized, _, err := avrojson.Normalize(body)
			if err != nil {
				failure.Code = "invalid_avro_json_payload"
				failure.cause = err
				return failure
			}
			body = normalized
		}
	}
	if err := json.Unmarshal(body, output); err != nil {
		failure.Code = "invalid_response"
		failure.cause = err
		return failure
	}
	return nil
}
