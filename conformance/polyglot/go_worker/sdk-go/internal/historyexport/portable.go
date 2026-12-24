package historyexport

import (
	"crypto/fips140"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
)

// PortableSchema names the portable history envelope.
const PortableSchema = "durable-workflow.portable.history-export"

// VerifyPortableEnvelope checks a portable history envelope: exactly its
// four members, the schema and revision, the outer integrity block (and the
// signature when signingKey is set) and a complete, unframed replay body. It
// returns the decoded replay body.
func VerifyPortableEnvelope(wire []byte, signingKey string) (map[string]any, error) {
	decoded, err := Decode(wire)
	if err != nil {
		return nil, err
	}
	outer, _ := decoded.(map[string]any)
	body, bodyOK := outer["replay_body"].(map[string]any)
	integrity, integrityOK := outer["integrity"].(map[string]any)
	if len(outer) != 4 || outer["schema"] != PortableSchema ||
		outer["schema_version"] != json.Number("1") || !bodyOK || !integrityOK {
		return nil, errors.New("unsupported portable workflow history export envelope")
	}
	delete(outer, "integrity")
	if err := verifyPortableReplayIntegrity(integrity, outer, signingKey); err != nil {
		return nil, err
	}
	return body, validatePortableReplayBody(body)
}

// VerifyLegacyEnvelope checks the integrity block of a v2 or v3 bundle.
func VerifyLegacyEnvelope(wire []byte, signingKey string) error {
	decoded, err := Decode(wire)
	if err != nil {
		return err
	}
	outer, _ := decoded.(map[string]any)
	integrity, ok := outer["integrity"].(map[string]any)
	if !ok {
		return errors.New("workflow history export is missing integrity metadata")
	}
	delete(outer, "integrity")
	return verifyPortableReplayIntegrity(integrity, outer, signingKey)
}

func verifyPortableReplayIntegrity(integrity, export map[string]any, signingKey string) error {
	canonical, err := EncodeCanonical(export)
	if err != nil {
		return err
	}
	if !hasChecksum(canonical, integrity) {
		if canonical, err = EncodeCanonical(asPHPArrays(export)); err != nil {
			return err
		}
	}
	if integrity["canonicalization"] != "json-recursive-ksort-v1" || integrity["checksum_algorithm"] != "sha256" ||
		!hasChecksum(canonical, integrity) {
		return errors.New("portable workflow history checksum verification failed")
	}
	if integrity["key_id"] != nil && !nonemptyHistoryString(integrity["key_id"]) {
		return errors.New("portable workflow history signature has an invalid key ID")
	}
	algorithm, signature := integrity["signature_algorithm"], integrity["signature"]
	if algorithm == nil && signature == nil {
		if signingKey != "" {
			return errors.New("portable workflow history signature is required when a signing key is configured")
		}
		return nil
	}
	value, _ := signature.(string)
	if algorithm != "hmac-sha256" || signingKey == "" || len(value) != sha256.Size*2 {
		return errors.New("portable workflow history signature verification requires HMAC-SHA256 and a signing key")
	}
	// Go's HMAC constructor panics on keys below 112 bits in strict FIPS mode.
	if fips140.Enforced() && len(signingKey) < 14 {
		return errors.New("portable workflow history signature verification requires a signing key of at least 14 bytes in FIPS-only mode")
	}
	mac := hmac.New(sha256.New, []byte(signingKey))
	_, _ = mac.Write(canonical)
	if !hmac.Equal([]byte(value), []byte(hex.EncodeToString(mac.Sum(nil)))) {
		return errors.New("portable workflow history signature verification failed")
	}
	return nil
}

func hasChecksum(canonical []byte, integrity map[string]any) bool {
	checksum := sha256.Sum256(canonical)
	return integrity["checksum"] == hex.EncodeToString(checksum[:])
}

// asPHPArrays is what Servers 3.0 to 3.76.0 compute the checksum over, wrongly.
// An empty map is a list there, and so is a map with the keys "0", "1" and so
// on, although the file shows maps.
//
// Delete this in the first release after the one for Server 3.77.0. Then no
// supported Server writes such files.
func asPHPArrays(value any) any {
	switch value := value.(type) {
	case []any:
		list := make([]any, len(value))
		for i, item := range value {
			list[i] = asPHPArrays(item)
		}
		return list
	case map[string]any:
		list, object := make([]any, 0, len(value)), make(map[string]any, len(value))
		for i := range len(value) {
			if item, exists := value[strconv.Itoa(i)]; exists {
				list = append(list, asPHPArrays(item))
			}
		}
		if len(list) == len(value) {
			return list
		}
		for name, item := range value {
			object[name] = asPHPArrays(item)
		}
		return object
	default:
		return value
	}
}

func validatePortableReplayBody(body map[string]any) error {
	for _, key := range []string{"schema", "schema_version", "integrity", "workflow_task_open_turn"} {
		if _, exists := body[key]; exists {
			return errors.New("portable workflow history requires an unframed body with closed turns")
		}
	}
	workflow, _ := body["workflow"].(map[string]any)
	if !nonemptyHistoryString(workflow["workflow_type"]) || !nonemptyHistoryString(workflow["instance_id"]) ||
		!nonemptyHistoryString(workflow["run_id"]) {
		return errors.New("portable workflow history export is missing its workflow identity")
	}
	if body["history_complete"] != true || workflow["details_state"] == "pruned" || !portableReplayUnredacted(body["redaction"]) {
		return errors.New("portable workflow replay requires complete, unredacted history")
	}
	payloads, _ := body["payloads"].(map[string]any)
	arguments, _ := payloads["arguments"].(map[string]any)
	if payloads["codec"] != "avro" || arguments["available"] != true || arguments["data"] == nil {
		return errors.New("portable workflow replay requires recorded Avro arguments")
	}
	return nil
}

func portableReplayUnredacted(raw any) bool {
	if raw == nil {
		return true
	}
	redaction, ok := raw.(map[string]any)
	if !ok || (redaction["applied"] != nil && redaction["applied"] != false) {
		return false
	}
	paths, ok := redaction["paths"].([]any)
	return redaction["paths"] == nil || (ok && len(paths) == 0)
}

func nonemptyHistoryString(raw any) bool {
	value, ok := raw.(string)
	return ok && strings.TrimSpace(value) != ""
}
