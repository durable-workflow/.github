package worker

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"strconv"
	"strings"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

const (
	memoUpsertCommand            = "upsert_memo"
	searchAttributeUpsertCommand = "upsert_search_attributes"
	memoUpsertsCapability        = "memo_upserts"
	typedAttributesCapability    = "typed_search_attributes"
)

// metadataFields are the upsert_memo and upsert_search_attributes members
// of a workflow command.
type metadataFields struct {
	Entries        *avroEnvelope     `json:"entries,omitempty"`
	Attributes     map[string]any    `json:"attributes,omitempty"`
	AttributeTypes map[string]string `json:"attribute_types,omitempty"`
}

// metadataStep is a recorded MemoUpserted or SearchAttributesUpserted event.
type metadataStep struct {
	memo       *avro.Value
	attributes map[string]json.RawMessage
	types      map[string]string
	sequence   int
}

func (step *metadataStep) kind() string {
	if step.memo != nil {
		return "memo upsert"
	}
	return "search attribute upsert"
}

func recordedMetadata(event historyEvent, decode avro.DecodeOptions) (replayStep, error) {
	if event.Recorded.IsZero() {
		return replayStep{}, errors.New("metadata upsert history has no recording time")
	}
	var payload struct {
		Entries        json.RawMessage `json:"entries"`
		Attributes     json.RawMessage `json:"attributes"`
		AttributeTypes json.RawMessage `json:"attribute_types"`
	}
	if err := json.Unmarshal(event.Payload, &payload); err != nil {
		return replayStep{}, errors.New("invalid metadata upsert history")
	}
	step := &metadataStep{sequence: event.Sequence}
	if event.Kind == "MemoUpserted" {
		envelope, err := parseReplayEnvelope(payload.Entries)
		if err != nil || envelope.blob == "" {
			return replayStep{}, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, reason: "memo_entries_invalid",
				cause: errors.New("memo entries require an inline Avro envelope")}
		}
		entries, err := decode.DecodeBlob(envelope.blob)
		if _, isMap := entries.Entries(); err != nil || !isMap {
			return replayStep{}, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, reason: "memo_entries_invalid",
				cause: errors.New("memo entries are not an Avro map")}
		}
		step.memo = &entries
	} else {
		if err := readPHPObject(payload.Attributes, &step.attributes); err != nil || len(step.attributes) == 0 {
			return replayStep{}, errors.New("search attribute upsert history has no attributes")
		}
		if err := readPHPObject(payload.AttributeTypes, &step.types); err != nil {
			return replayStep{}, errors.New("search attribute upsert history has invalid attribute types")
		}
	}
	return replayStep{resolved: event.Recorded, metadata: step}, nil
}

// readPHPObject reads a JSON object that PHP-compatible writers spell [] when
// it is empty.
func readPHPObject[T any](raw json.RawMessage, out *map[string]T) error {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || bytes.Equal(raw, []byte("null")) || bytes.Equal(raw, []byte("[]")) {
		*out = nil
		return nil
	}
	return json.Unmarshal(raw, out)
}

func (r *workflowReplay) upsertMetadata(upsert workflowcontext.MetadataUpsert, source workflowcontext.Source) error {
	if err := r.canRun(); err != nil {
		return err
	}
	memo := upsert.Attributes == nil
	if r.cursor == len(r.steps) {
		return r.recordMetadata(upsert, memo, source)
	}
	step := r.steps[r.cursor]
	if step.metadata == nil || (step.metadata.memo != nil) != memo {
		authored := "search attribute upsert"
		if memo {
			authored = "memo upsert"
		}
		return r.wrongCommand(authored, step.kind(), source)
	}
	if memo {
		authored, err := r.reader.codec.DecodeOptions.DecodeBlob(upsert.Memo)
		if err != nil || !authored.Equal(*step.metadata.memo) {
			r.fault = shapeMismatch(r.cursor+1, "memo upsert", "memo upsert", "memo_update_mismatch",
				"workflow changed the memo entries it upserts", source)
			return r.fault
		}
	} else if reason := compareSearchAttributes(upsert, step.metadata); reason != "" {
		r.fault = shapeMismatch(r.cursor+1, "search attribute upsert", "search attribute upsert", reason,
			"workflow changed the search attributes it upserts", source)
		return r.fault
	}
	// The upsert is synchronous within its turn and does not advance the clock.
	r.advanceReplayCursor()
	return nil
}

func (r *workflowReplay) recordMetadata(upsert workflowcontext.MetadataUpsert, memo bool, source workflowcontext.Source) error {
	if r.observing {
		// A query or update validation stops at the frontier, as it does
		// for a side effect.
		return r.yield(nil)
	}
	if r.offline {
		reason := "search_attribute_update_missing"
		if memo {
			reason = "memo_update_mismatch"
		}
		r.fault = shapeMismatch(r.cursor+1, "metadata upsert", "recorded completion", reason,
			"workflow authored a memo or search attribute upsert beyond its recorded history", source)
		return r.fault
	}
	command := workflowCommand{Type: searchAttributeUpsertCommand, source: source}
	if memo {
		command.Type = memoUpsertCommand
		command.Entries = &avroEnvelope{Codec: "avro", Blob: upsert.Memo}
	} else {
		command.Attributes, command.AttributeTypes = upsert.Attributes, upsert.Types
	}
	// Native assigns the command sequence from batch order.
	r.prefix = append(r.prefix, command)
	return nil
}

// compareSearchAttributes compares an authored upsert with the recorded one
// as Native normalized it: trimmed strings, an empty string as a removal.
// It returns a replay reason, or "" when they match.
func compareSearchAttributes(upsert workflowcontext.MetadataUpsert, recorded *metadataStep) string {
	if len(upsert.Attributes) != len(recorded.attributes) {
		return "search_attribute_value_mismatch"
	}
	for key, authored := range upsert.Attributes {
		raw, present := recorded.attributes[key]
		if !present {
			return "search_attribute_value_mismatch"
		}
		normalized := normalizeSearchAttribute(authored)
		if !sameSearchAttributeValue(normalized, raw) {
			return "search_attribute_value_mismatch"
		}
		if normalized != nil && recorded.types != nil && recorded.types[key] != upsert.Types[key] {
			return "search_attribute_type_mismatch"
		}
	}
	return ""
}

// normalizeSearchAttribute applies Native's UpsertSearchAttributesCall rules.
func normalizeSearchAttribute(value any) any {
	switch value := value.(type) {
	case string:
		if trimmed := phpTrim(value); trimmed != "" {
			return trimmed
		}
		return nil
	case []any:
		list := make([]any, len(value))
		for i, item := range value {
			text, _ := item.(string)
			list[i] = phpTrim(text)
		}
		return list
	default:
		return value
	}
}

func phpTrim(text string) string {
	return strings.Trim(text, " \t\n\r\x00\x0b")
}

func sameSearchAttributeValue(authored any, raw json.RawMessage) bool {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var recorded any
	if decoder.Decode(&recorded) != nil {
		return false
	}
	switch authored := authored.(type) {
	case nil:
		return recorded == nil
	case string, bool:
		return recorded == authored
	case int64:
		number, ok := recorded.(json.Number)
		value, err := strconv.ParseInt(string(number), 10, 64)
		return ok && err == nil && value == authored
	case float64:
		number, ok := recorded.(json.Number)
		value, err := strconv.ParseFloat(string(number), 64)
		return ok && err == nil && !math.IsNaN(value) && value == authored
	case []any:
		items, ok := recorded.([]any)
		if !ok || len(items) != len(authored) {
			return false
		}
		for i := range items {
			if items[i] != authored[i] {
				return false
			}
		}
		return true
	default:
		return false
	}
}
