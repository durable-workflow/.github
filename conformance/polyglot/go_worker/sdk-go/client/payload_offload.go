package client

import (
	"context"
	"encoding/json"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/internal/transport"
)

// The client reuses the Server's storage policy for this long, as the PHP
// and Rust clients do.
const payloadPolicyTTL = time.Minute

// defaultRequestPayloadBytes is Native's ordinary request body limit when
// discovery omits limits.max_payload_bytes.
const defaultRequestPayloadBytes = 2 << 20

type payloadPolicy struct {
	transport transport.ExternalPayloadTransport
	// threshold is the largest input kept inline.
	threshold int64
	// maxBytes is the largest input the Server stores by reference.
	maxBytes int64
	// requestBytes is the ordinary request body limit.
	requestBytes int64
	configured   bool
	available    bool
}

type payloadPolicyCache struct {
	mu     sync.Mutex
	policy payloadPolicy
	read   time.Time
	now    func() time.Time
}

func (c *Client) payloadPolicy(ctx context.Context) (payloadPolicy, error) {
	cache := c.payloadPolicies
	cache.mu.Lock()
	policy, read := cache.policy, cache.read
	cache.mu.Unlock()
	now := cache.now()
	if !read.IsZero() && now.Sub(read) < payloadPolicyTTL && !now.Before(read) {
		return policy, nil
	}
	var discovery struct {
		Namespace transport.ExternalPayloadNamespace `json:"namespace"`
		Limits    struct {
			MaxPayloadBytes int64 `json:"max_payload_bytes"`
		} `json:"limits"`
	}
	if err := c.request(ctx, "discover external payload storage", http.MethodGet, "/api/cluster/info", nil, &discovery); err != nil {
		return payloadPolicy{}, err
	}
	storage := discovery.Namespace.Storage
	policy = payloadPolicy{
		transport:    storage.Transport,
		requestBytes: discovery.Limits.MaxPayloadBytes,
		configured:   storage.Configured && storage.Enabled,
		available:    discovery.Namespace.AvailableFor(c.http.Namespace()),
	}
	if policy.requestBytes <= 0 {
		policy.requestBytes = defaultRequestPayloadBytes
	}
	// Native defaults the threshold to the request limit.
	policy.threshold = policy.requestBytes
	if storage.ThresholdBytes != nil && *storage.ThresholdBytes >= 1 {
		policy.threshold = *storage.ThresholdBytes
	}
	policy.maxBytes = storage.Transport.Limits.MaxBytes
	if policy.maxBytes <= 0 {
		policy.maxBytes = policy.requestBytes
	}
	cache.mu.Lock()
	cache.policy, cache.read = policy, now
	cache.mu.Unlock()
	return policy, nil
}

// offloadInputs stores the inline inputs of body that the Server's policy
// keeps by reference and puts each reference in its envelope. It follows
// the PHP and Rust clients:
//
//  1. An input larger than the Server's external maximum is refused with
//     external_payload_oversized.
//  2. Every input larger than threshold_bytes is offloaded.
//  3. While the request body is still over the request limit, the largest
//     remaining input is offloaded too. If the body can't fit, the request
//     is refused with payload_too_large.
//  4. When storage is not configured and the body fits, it is sent inline.
//     Otherwise an offload without available storage is refused with
//     external_payload_unavailable. Nothing falls back to inline.
//
// The body is measured as JSON with each offloaded input replaced by a
// reference of its final size. Nothing is uploaded until the plan fits.
func (c *Client) offloadInputs(ctx context.Context, operation string, body any, inputs ...*payloadEnvelope) error {
	if !c.offloadLarge {
		return nil
	}
	var candidates []*payloadEnvelope
	for _, input := range inputs {
		if input != nil && input.External == nil && input.Blob != "" {
			candidates = append(candidates, input)
		}
	}
	if len(candidates) == 0 {
		return nil
	}
	policy, err := c.payloadPolicy(ctx)
	if err != nil {
		return err
	}
	slices.SortStableFunc(candidates, func(a, b *payloadEnvelope) int { return len(b.Blob) - len(a.Blob) })
	if int64(len(candidates[0].Blob)) > policy.maxBytes {
		return wrapError(c.http, operation, "external_payload_oversized", nil)
	}
	size := func() (int64, error) {
		raw, err := json.Marshal(body)
		return int64(len(raw)), err
	}
	inline, err := size()
	if err != nil {
		return err
	}
	if !policy.configured && inline <= policy.requestBytes {
		return nil
	}
	blobs := make([]string, len(candidates))
	for index, candidate := range candidates {
		blobs[index] = candidate.Blob
	}
	selected := 0
	mark := func() {
		placeholder := placeholderReference(len(blobs[selected]))
		candidates[selected].Blob, candidates[selected].External = "", &placeholder
		selected++
	}
	for selected < len(candidates) && int64(len(blobs[selected])) > policy.threshold {
		mark()
	}
	for {
		planned, err := size()
		if err != nil {
			return err
		}
		if planned <= policy.requestBytes {
			break
		}
		if selected == len(candidates) {
			return wrapError(c.http, operation, "payload_too_large", nil)
		}
		mark()
	}
	if selected == 0 {
		return nil
	}
	if !policy.available {
		return wrapError(c.http, operation, "external_payload_unavailable", nil)
	}
	uploaded := make(map[string]payloadEnvelope, selected)
	for index := range selected {
		envelope, found := uploaded[blobs[index]]
		if !found {
			reference, wire, err := c.http.UploadExternalPayload(ctx, policy.transport, blobs[index])
			if err != nil {
				return clientError(err)
			}
			envelope = payloadEnvelope{Codec: "avro", External: &wire, reference: reference}
			uploaded[blobs[index]] = envelope
		}
		*candidates[index] = envelope
	}
	return nil
}

// placeholderReference has the size of a runtime reference to size bytes.
func placeholderReference(size int) json.RawMessage {
	return json.RawMessage(`{"schema":"durable-workflow.v2.runtime-external-payload-reference.v1",` +
		`"reference_id":"ep_00000000000000000000000000","codec":"avro","size_bytes":` + strconv.Itoa(size) +
		`,"sha256":"` + strings.Repeat("0", 64) + `"}`)
}
