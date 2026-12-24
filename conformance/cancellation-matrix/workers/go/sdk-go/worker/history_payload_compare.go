package worker

import (
	"bytes"
	"encoding/json"

	"go.durable-workflow.com/sdk/avro"
)

// sameHistoryPayload reports whether two copies of one event payload, read
// from different history pages, record the same values.
//
// Pages are decided one by one, so with Avro JSON workflow-task responses
// one copy can arrive as Avro JSON, normalized to the canonical binary
// envelope, and the other as the Server's stored binary. The two can differ
// in JSON spelling and, for a map stored in another key order, in the blob
// bytes. Inline Avro envelopes therefore compare by decoded Value; every other
// member compares as JSON. The Server stores a few payloads as bare frames,
// such as an ActivityFailed event's activity.exception.details, and an Avro
// JSON response presents them as envelopes, so a bare frame also matches an
// envelope with the same Value. A blob that does not decode, such as a
// protected frame, compares by its exact text.
func sameHistoryPayload(left, right json.RawMessage, decode avro.DecodeOptions) bool {
	if bytes.Equal(left, right) {
		return true
	}
	first, err := decodeHistoryJSON(left)
	if err != nil {
		return false
	}
	second, err := decodeHistoryJSON(right)
	return err == nil && sameHistoryJSON(first, second, decode)
}

func sameHistoryJSON(left, right any, decode avro.DecodeOptions) bool {
	if blob, bare := left.(string); bare {
		if envelope, ok := right.(map[string]any); ok {
			other, ok := inlineAvroBlob(envelope)
			return ok && sameDecodedAvroBlob(blob, other, decode)
		}
	}
	if blob, bare := right.(string); bare {
		if envelope, ok := left.(map[string]any); ok {
			other, ok := inlineAvroBlob(envelope)
			return ok && sameDecodedAvroBlob(other, blob, decode)
		}
	}
	switch l := left.(type) {
	case map[string]any:
		r, ok := right.(map[string]any)
		if !ok || len(l) != len(r) {
			return false
		}
		if leftBlob, ok := inlineAvroBlob(l); ok {
			rightBlob, ok := inlineAvroBlob(r)
			return ok && sameAvroBlob(leftBlob, rightBlob, decode)
		}
		for key, value := range l {
			other, ok := r[key]
			if !ok || !sameHistoryJSON(value, other, decode) {
				return false
			}
		}
		return true
	case []any:
		r, ok := right.([]any)
		if !ok || len(l) != len(r) {
			return false
		}
		for i := range l {
			if !sameHistoryJSON(l[i], r[i], decode) {
				return false
			}
		}
		return true
	case json.Number:
		r, ok := right.(json.Number)
		return ok && l == r
	default:
		return left == right
	}
}

// inlineAvroBlob returns the blob of an exact {"codec":"avro","blob":…}
// envelope.
func inlineAvroBlob(object map[string]any) (string, bool) {
	if len(object) != 2 || object["codec"] != "avro" {
		return "", false
	}
	blob, ok := object["blob"].(string)
	return blob, ok
}

func sameAvroBlob(left, right string, decode avro.DecodeOptions) bool {
	return left == right || sameDecodedAvroBlob(left, right, decode)
}

// sameDecodedAvroBlob reports whether two blobs decode to equal Values.
func sameDecodedAvroBlob(left, right string, decode avro.DecodeOptions) bool {
	first, err := decode.DecodeBlob(left)
	if err != nil {
		return false
	}
	second, err := decode.DecodeBlob(right)
	return err == nil && first.Equal(second)
}
