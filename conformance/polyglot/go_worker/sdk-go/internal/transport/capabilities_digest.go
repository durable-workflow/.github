package transport

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"maps"
	"net/http"
	"slices"
	"strings"
	"sync"
	"time"
)

// Worker answers without the repeated server_capabilities object
// (server#1262; Server docs/contracts/server-capabilities-digest.md).
//
// A worker-plane request names the capabilities this transport holds with
// X-Durable-Workflow-Server-Capabilities-Digest: the digest of the object,
// or "none". A Server that supports the header answers with each copy of
// its current capabilities either tagged with a "digest" member, which the
// transport strips and keeps for later requests, or replaced by the
// 71-byte digest string, which the transport puts back before anything
// decodes the answer, so decoders always see the complete object.
//
// The Server only replaces copies with the digest that request sent, so an
// answer is resolved against the pair captured when its request was sent,
// not the pair held when it arrives. Overlapping requests across a change
// of capabilities (a rolling deploy) each restore their own object.
const (
	// CapabilitiesDigestHeader carries the held digest, or "none".
	CapabilitiesDigestHeader = "X-Durable-Workflow-Server-Capabilities-Digest"
	// workerProtocolHeader marks a worker-plane request.
	workerProtocolHeader = "X-Durable-Workflow-Protocol-Version"
	capabilitiesField    = "server_capabilities"
	capabilitiesPrefix   = "sha256:"
	// capabilitiesMaxDepth covers the top level and up to two objects deep,
	// as in a carried poll's activity_poll.answer or workflow_poll.answer.
	capabilitiesMaxDepth = 3
	// capabilitiesReadTimeout bounds the cluster/info read that recovers a
	// digest the transport cannot resolve.
	capabilitiesReadTimeout = 10 * time.Second
)

var capabilitiesKey = []byte(`"` + capabilitiesField + `"`)

// capabilitiesPair is one digest and the compact capabilities object it
// names, without the digest member. The zero pair holds nothing.
type capabilitiesPair struct {
	digest string
	block  json.RawMessage
}

// header is the header value a request captured with this pair sends.
func (pair capabilitiesPair) header() string {
	if pair.digest == "" || pair.block == nil {
		return "none"
	}
	return pair.digest
}

// capabilitiesDigest is the newest pair the transport learned. Copies of
// the transport (the poll transport) share it, and the worker's pollers use
// it concurrently.
type capabilitiesDigest struct {
	mu   sync.Mutex
	held capabilitiesPair
	// discovered is the pair read from discovery, which a worker adopts
	// when an answer names its digest as current without a tagged copy.
	discovered capabilitiesPair
}

// capture returns the pair a request is sent with. Its answer resolves
// against this pair.
func (d *capabilitiesDigest) capture() capabilitiesPair {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.held
}

// learn keeps pair for requests sent afterwards.
func (d *capabilitiesDigest) learn(pair capabilitiesPair) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.held = pair
}

// discover keeps the capabilities read from discovery.
func (d *capabilitiesDigest) discover(pair capabilitiesPair) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.discovered = pair
}

// adopt holds the discovered pair when current, the digest an answer named
// as the Server's current one, is its digest and the held pair's isn't.
//
// A registration answer acknowledges the worker's manifest entries in its
// own copy of the capabilities, such as continue_as_new_target_build. That
// copy differs from the current capabilities, so the Server neither elides
// nor tags it, and without this the worker's first poll from each poller
// would be answered in full. Discovery's copy is the current object.
func (d *capabilitiesDigest) adopt(current string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if current != "" && d.held.digest != current && d.discovered.digest == current && d.discovered.block != nil {
		d.held = d.discovered
	}
}

// discoveryCapabilities is the part of GET /api/cluster/info the digest
// handling reads.
//
// worker_protocol.answer_capabilities is the object a digest string names,
// and answer_capabilities_digest is its digest.
type discoveryCapabilities struct {
	WorkerProtocol struct {
		AnswerCapabilities       json.RawMessage `json:"answer_capabilities"`
		AnswerCapabilitiesDigest json.RawMessage `json:"answer_capabilities_digest"`
	} `json:"worker_protocol"`
}

// named is the object a digest string names, in compact JSON, with the
// digest the Server publishes for it when that is well formed. ok is false
// when discovery doesn't have the object.
func (discovery discoveryCapabilities) named() (pair capabilitiesPair, ok bool) {
	protocol := discovery.WorkerProtocol
	block := protocol.AnswerCapabilities
	if !isJSONObject(block) {
		return capabilitiesPair{}, false
	}
	var digest string
	if json.Unmarshal(protocol.AnswerCapabilitiesDigest, &digest) == nil && wellFormedDigest(digest) {
		pair.digest = digest
	}
	var compact bytes.Buffer
	if json.Compact(&compact, block) != nil {
		return capabilitiesPair{}, false
	}
	pair.block = compact.Bytes()
	return pair, true
}

// wellFormedDigest reports whether digest is "sha256:" and 64 lowercase hex
// digits.
func wellFormedDigest(digest string) bool {
	hexDigits, ok := strings.CutPrefix(digest, capabilitiesPrefix)
	if !ok || len(hexDigits) != sha256.Size*2 {
		return false
	}
	for _, r := range hexDigits {
		if (r < '0' || r > '9') && (r < 'a' || r > 'f') {
			return false
		}
	}
	return true
}

// discoveredCapabilities is the pair for the object a digest names in
// discovery (see discoveryCapabilities.named): its compact JSON and the
// digest the Server computes over it.
func discoveredCapabilities(body []byte) (capabilitiesPair, bool) {
	var discovery discoveryCapabilities
	if json.Unmarshal(body, &discovery) != nil {
		return capabilitiesPair{}, false
	}
	pair, ok := discovery.named()
	if !ok {
		return capabilitiesPair{}, false
	}
	sum := sha256.Sum256(pair.block)
	return capabilitiesPair{digest: capabilitiesPrefix + hex.EncodeToString(sum[:]), block: pair.block}, true
}

// forget drops the held pair, so the next request sends "none" and learns a
// tagged copy again.
func (d *capabilitiesDigest) forget() {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.held = capabilitiesPair{}
}

// unknownDigest selects what replaces a digest string that names neither
// the pair a request was sent with nor a tagged copy in the same answer.
type unknownDigest int

const (
	// unknownReport stops and reports the digest.
	unknownReport unknownDigest = iota
	// unknownSubstitute uses capabilities read separately (cluster/info).
	unknownSubstitute
	// unknownDrop removes the field; the answer is used without it.
	unknownDrop
)

// capabilitiesRestore is the outcome of restoring one answer body.
type capabilitiesRestore struct {
	// body is the rewritten answer, or nil when it needs no change.
	body []byte
	// learned is the newest tagged pair in the answer, if any.
	learned *capabilitiesPair
	// unknown is a digest string the answer could not resolve (with
	// unknownReport only). body is nil then.
	unknown string
	// substituted lists each digest string replaced by the substitute
	// (with unknownSubstitute only).
	substituted []string
}

// restoreCapabilities strips and learns tagged copies, then replaces digest
// strings with the pair sent or a tagged copy in the same answer. A body
// that is not a JSON object is left to its decoder.
func restoreCapabilities(body []byte, sent capabilitiesPair, mode unknownDigest, substitute json.RawMessage) capabilitiesRestore {
	var result capabilitiesRestore
	if !bytes.Contains(body, capabilitiesKey) {
		return result
	}
	root := parseCapabilitiesLevel(body, 1)
	if root == nil {
		return result
	}
	learned := map[string]json.RawMessage{}
	root.learn(learned, &result.learned)
	unknown, ok := root.resolve(sent, learned, mode, substitute, &result.substituted)
	if !ok {
		result.unknown = unknown
		return result
	}
	if root.changed {
		encoded, err := root.encode()
		if err != nil {
			return capabilitiesRestore{}
		}
		result.body = encoded
	}
	return result
}

// capabilitiesLevel is one JSON object of an answer, down to the depth at
// which the Server replaces copies. Only members that contain a
// server_capabilities key are parsed further.
type capabilitiesLevel struct {
	fields   map[string]json.RawMessage
	children map[string]*capabilitiesLevel
	changed  bool
}

func parseCapabilitiesLevel(raw []byte, depth int) *capabilitiesLevel {
	if !isJSONObject(raw) {
		return nil
	}
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil || fields == nil {
		return nil
	}
	level := &capabilitiesLevel{fields: fields}
	if depth >= capabilitiesMaxDepth {
		return level
	}
	for name, value := range fields {
		if name == capabilitiesField || !bytes.Contains(value, capabilitiesKey) {
			continue
		}
		if child := parseCapabilitiesLevel(value, depth+1); child != nil {
			if level.children == nil {
				level.children = map[string]*capabilitiesLevel{}
			}
			level.children[name] = child
		}
	}
	return level
}

// learn strips the digest member from tagged copies at this level and
// below, and records each pair. newest ends at the shallowest tagged copy
// (the top-level one in practice; every copy names the same object).
func (level *capabilitiesLevel) learn(learned map[string]json.RawMessage, newest **capabilitiesPair) {
	for _, name := range slices.Sorted(maps.Keys(level.children)) {
		level.children[name].learn(learned, newest)
	}
	value, ok := level.fields[capabilitiesField]
	if !ok || !isJSONObject(value) {
		return
	}
	var members map[string]json.RawMessage
	if json.Unmarshal(value, &members) != nil {
		return
	}
	var digest string
	if json.Unmarshal(members["digest"], &digest) != nil || !strings.HasPrefix(digest, capabilitiesPrefix) {
		return
	}
	delete(members, "digest")
	block, err := encodeJSONObject(members)
	if err != nil {
		return
	}
	level.fields[capabilitiesField] = block
	level.changed = true
	learned[digest] = block
	*newest = &capabilitiesPair{digest: digest, block: block}
}

// resolve replaces digest strings at this level and below. It returns the
// first digest it cannot resolve with unknownReport, and appends each digest
// it replaces with substitute to substituted.
func (level *capabilitiesLevel) resolve(sent capabilitiesPair, learned map[string]json.RawMessage, mode unknownDigest, substitute json.RawMessage,
	substituted *[]string) (string, bool) {
	if value, ok := level.fields[capabilitiesField]; ok && len(value) > 0 && value[0] == '"' {
		var digest string
		if json.Unmarshal(value, &digest) == nil && strings.HasPrefix(digest, capabilitiesPrefix) {
			switch block, known := learned[digest]; {
			case known:
				level.fields[capabilitiesField] = block
			case sent.block != nil && digest == sent.digest:
				level.fields[capabilitiesField] = sent.block
			case mode == unknownSubstitute && substitute != nil:
				level.fields[capabilitiesField] = substitute
				*substituted = append(*substituted, digest)
			case mode == unknownReport:
				return digest, false
			default:
				delete(level.fields, capabilitiesField)
			}
			level.changed = true
		}
	}
	for _, child := range level.children {
		if unknown, ok := child.resolve(sent, learned, mode, substitute, substituted); !ok {
			return unknown, false
		}
		level.changed = level.changed || child.changed
	}
	return "", true
}

func (level *capabilitiesLevel) encode() ([]byte, error) {
	for name, child := range level.children {
		if !child.changed {
			continue
		}
		encoded, err := child.encode()
		if err != nil {
			return nil, err
		}
		level.fields[name] = encoded
	}
	return encodeJSONObject(level.fields)
}

func encodeJSONObject(fields map[string]json.RawMessage) ([]byte, error) {
	var buffer bytes.Buffer
	encoder := json.NewEncoder(&buffer)
	// Keep payload text as the Server wrote it.
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(fields); err != nil {
		return nil, err
	}
	return bytes.TrimSuffix(buffer.Bytes(), []byte("\n")), nil
}

func isJSONObject(raw []byte) bool {
	raw = bytes.TrimLeft(raw, " \t\r\n")
	return len(raw) > 0 && raw[0] == '{'
}

// captureCapabilities sets the digest header on a worker-plane request and
// returns the pair it was sent with, or nil when the request does not opt in.
func (c *HTTP) captureCapabilities(request *http.Request, header string) *capabilitiesPair {
	if c.capabilities == nil || header != workerProtocolHeader {
		return nil
	}
	pair := c.capabilities.capture()
	request.Header.Set(CapabilitiesDigestHeader, pair.header())
	return &pair
}

// discoverCapabilities keeps the capabilities of a successful discovery
// read, for adopt.
func (c *HTTP) discoverCapabilities(method, path string, status int, reply answer) {
	if c.capabilities == nil || method != http.MethodGet || path != discoveryPath || status < 200 || status >= 300 ||
		reply.err != nil || reply.tooLarge {
		return
	}
	if pair, ok := discoveredCapabilities(reply.body); ok {
		c.capabilities.discover(pair)
	}
}

// restoreAnswerCapabilities puts the capabilities back into an answer to an
// opted-in request before anything decodes it, and learns any tagged copy.
//
// A digest the transport cannot resolve should not happen. The answer is
// never repeated to recover it: a completion may already be committed, and
// its answer can carry the next leased task. A success answer is kept, and
// the capabilities are read from GET /api/cluster/info in its place (see
// readAnswerCapabilities). When that read names the unresolved digest for
// its answer capabilities, the transport holds that pair; otherwise it
// forgets the held digest. In an error answer the copy is dropped.
func (c *HTTP) restoreAnswerCapabilities(ctx context.Context, operation string, status int, reply *answer) {
	if reply.sent == nil || reply.err != nil || reply.tooLarge {
		return
	}
	result := restoreCapabilities(reply.body, *reply.sent, unknownReport, nil)
	if result.learned != nil {
		c.capabilities.learn(*result.learned)
	}
	if result.unknown == "" {
		if result.learned == nil {
			c.capabilities.adopt(reply.current)
		}
		if result.body != nil {
			reply.body = result.body
		}
		return
	}
	c.capabilities.forget()
	mode, substitute := unknownDrop, capabilitiesPair{}
	if status >= 200 && status < 300 {
		if read, ok := c.readAnswerCapabilities(ctx); ok {
			mode, substitute = unknownSubstitute, read
		}
	}
	restored := restoreCapabilities(reply.body, *reply.sent, mode, substitute.block)
	if restored.body != nil {
		reply.body = restored.body
	}
	// Later requests start again from "none", whatever this answer tagged,
	// unless the read names the digest this answer could not resolve.
	held := substitute.digest != "" && len(restored.substituted) > 0 &&
		!slices.ContainsFunc(restored.substituted, func(digest string) bool { return digest != substitute.digest })
	if held {
		c.capabilities.learn(substitute)
	} else {
		c.capabilities.forget()
	}
	if c.logger != nil {
		next := "asking for full capabilities next"
		if held {
			next = "holding the capabilities cluster/info names for that digest"
		}
		c.logger.WarnContext(ctx, "Durable Workflow Server answered with a capabilities digest this worker cannot resolve; "+
			"keeping the answer and "+next,
			"operation", operation, "status", status, "digest", result.unknown,
			"sent", reply.sent.header(), "read_cluster_info", mode == unknownSubstitute, "held", held)
	}
}

// readAnswerCapabilities reads the object a digest string names from
// discovery, a read-only call. That is worker_protocol.answer_capabilities
// with its answer_capabilities_digest. ok is false when it
// can't be read. It never fails the request being restored: that answer is
// already received.
func (c *HTTP) readAnswerCapabilities(ctx context.Context) (capabilitiesPair, bool) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), capabilitiesReadTimeout)
	defer cancel()
	var discovery discoveryCapabilities
	if c.Request(ctx, "read server capabilities", http.MethodGet, discoveryPath, "", "", nil, &discovery) != nil {
		return capabilitiesPair{}, false
	}
	return discovery.named()
}
