package workflow

import (
	"errors"
	"fmt"
	"math"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

var (
	memoKeyPattern            = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)
	searchAttributeKeyPattern = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)
	integerKeyPattern         = regexp.MustCompile(`^-?[0-9]+$`)
)

// maxMetadataKeys is the Server's limit on memo keys and search attributes
// per run, which also bounds one upsert.
const maxMetadataKeys = 100

// The Server's fixed limits on one memo value and on all of an upsert's
// values, as Avro bytes, and on trimmed search attribute strings and list
// items, in characters.
const (
	maxMemoValueBytes  = 10_240
	maxMemoTotalBytes  = 65_536
	maxAttributeString = 2048
	maxAttributeItem   = 255
)

// UpsertMemo sets or removes entries of the run's memo. A nil value removes
// its key, and keys the call doesn't name keep their values. The memo is
// non-indexed metadata that the Server returns when it describes the run,
// and that a continue-as-new successor inherits.
//
// The worker records the change with an upsert_memo command in the workflow
// task that reaches the call, and the Server records MemoUpserted. Replay
// reads that event without sending the command again, and fails the
// workflow task with reason "memo_update_mismatch" when the workflow
// authors different entries at that point.
//
// Keys are 1 to 64 letters, digits, ".", "_", ":" and "-", and not an
// integer. Values are encoded as Avro values, as activity arguments are.
// The Server holds at most 100 keys, 10,240 Avro bytes per value and 65,536
// bytes in all. UpsertMemo returns an error for a call beyond these limits,
// and the Server refuses the workflow task's completion when the merged memo
// exceeds them. Memo entries are not sealed by a payload protector.
func UpsertMemo(ctx Context, entries map[string]any) error {
	defer workflowcontext.Pause(ctx.state())()
	if len(entries) == 0 {
		return errors.New("memo upsert requires at least one entry")
	}
	if len(entries) > maxMetadataKeys {
		return fmt.Errorf("memo upsert names %d keys, more than the %d a run holds", len(entries), maxMetadataKeys)
	}
	values := make(map[string]avro.Value, len(entries))
	for key, value := range entries {
		if !memoKeyPattern.MatchString(key) || integerKeyPattern.MatchString(key) {
			return fmt.Errorf("memo key %q must be 1 to 64 letters, digits, \".\", \"_\", \":\" or \"-\", and not an integer", key)
		}
		encoded, err := avro.ValueOf(value)
		if err != nil {
			return fmt.Errorf("memo entry %q: %w", key, err)
		}
		if size, err := avroSize(encoded); err != nil || size > maxMemoValueBytes {
			return fmt.Errorf("memo entry %q exceeds the %d-byte value limit", key, maxMemoValueBytes)
		}
		values[key] = encoded
	}
	blob, err := avro.EncodeBlob(avro.Map(values))
	if err != nil {
		return err
	}
	if size, err := avroSize(avro.Map(values)); err != nil || size > maxMemoTotalBytes {
		return fmt.Errorf("memo upsert exceeds the %d-byte total limit", maxMemoTotalBytes)
	}
	return workflowcontext.UpsertMetadata(ctx.state(), workflowcontext.MetadataUpsert{Memo: blob}, workflowcontext.Caller())
}

// SearchAttributeType is the indexed type of a search attribute.
type SearchAttributeType string

// The search attribute types that the Server indexes.
const (
	SearchAttributeTypeString      SearchAttributeType = "string"
	SearchAttributeTypeKeyword     SearchAttributeType = "keyword"
	SearchAttributeTypeKeywordList SearchAttributeType = "keyword_list"
	SearchAttributeTypeInt         SearchAttributeType = "int"
	SearchAttributeTypeFloat       SearchAttributeType = "float"
	SearchAttributeTypeBool        SearchAttributeType = "bool"
	SearchAttributeTypeDatetime    SearchAttributeType = "datetime"
)

// SearchAttributeUpdate sets one search attribute to a typed value, or
// removes it. Build one with SearchAttributeString, SearchAttributeKeyword,
// SearchAttributeKeywordList, SearchAttributeInt, SearchAttributeFloat,
// SearchAttributeBool, SearchAttributeDatetime or RemoveSearchAttribute.
type SearchAttributeUpdate struct {
	key     string
	kind    SearchAttributeType
	value   any
	removal bool
	err     error
}

// Key returns the search attribute the update changes.
func (update SearchAttributeUpdate) Key() string { return update.key }

// Type returns the update's indexed type. It is empty for a removal.
func (update SearchAttributeUpdate) Type() SearchAttributeType { return update.kind }

// SearchAttributeString sets key to a full-text string value. The Server
// trims surrounding whitespace, and an empty value removes the key.
func SearchAttributeString(key, value string) SearchAttributeUpdate {
	return SearchAttributeUpdate{key: key, kind: SearchAttributeTypeString, value: value, err: validText(key, value, maxAttributeString)}
}

// SearchAttributeKeyword sets key to an exact-match keyword. The Server
// trims surrounding whitespace, and an empty value removes the key.
func SearchAttributeKeyword(key, value string) SearchAttributeUpdate {
	return SearchAttributeUpdate{key: key, kind: SearchAttributeTypeKeyword, value: value, err: validText(key, value, maxAttributeString)}
}

// SearchAttributeKeywordList sets key to a list of keywords, which a list
// query matches by membership.
func SearchAttributeKeywordList(key string, values ...string) SearchAttributeUpdate {
	list := make([]any, len(values))
	var err error
	for i, value := range values {
		list[i] = value
		if err == nil {
			err = validText(key, value, maxAttributeItem)
		}
	}
	return SearchAttributeUpdate{key: key, kind: SearchAttributeTypeKeywordList, value: list, err: err}
}

// SearchAttributeInt sets key to a 64-bit integer.
func SearchAttributeInt(key string, value int64) SearchAttributeUpdate {
	return SearchAttributeUpdate{key: key, kind: SearchAttributeTypeInt, value: value}
}

// SearchAttributeFloat sets key to a finite floating-point number.
func SearchAttributeFloat(key string, value float64) SearchAttributeUpdate {
	var err error
	if math.IsNaN(value) || math.IsInf(value, 0) {
		err = fmt.Errorf("search attribute %q must be a finite number", key)
	}
	return SearchAttributeUpdate{key: key, kind: SearchAttributeTypeFloat, value: value, err: err}
}

// SearchAttributeBool sets key to a boolean.
func SearchAttributeBool(key string, value bool) SearchAttributeUpdate {
	return SearchAttributeUpdate{key: key, kind: SearchAttributeTypeBool, value: value}
}

// SearchAttributeDatetime sets key to an instant, sent in UTC with
// nanosecond precision. Pass a time derived from Context.Now, or from
// another replay-safe source, so every replay authors the same value.
func SearchAttributeDatetime(key string, value time.Time) SearchAttributeUpdate {
	var err error
	if value.IsZero() {
		err = fmt.Errorf("search attribute %q requires a time", key)
	}
	return SearchAttributeUpdate{
		key: key, kind: SearchAttributeTypeDatetime, value: value.UTC().Format(time.RFC3339Nano), err: err,
	}
}

// RemoveSearchAttribute removes key from the run's search attributes.
func RemoveSearchAttribute(key string) SearchAttributeUpdate {
	return SearchAttributeUpdate{key: key, removal: true}
}

// validText checks a string the way the Server's upsert normalizer does,
// on the value with PHP's trim applied.
func validText(key, value string, limit int) error {
	if !utf8.ValidString(value) {
		return fmt.Errorf("search attribute %q must be valid UTF-8", key)
	}
	if utf8.RuneCountInString(strings.Trim(value, " \t\n\r\x00\x0b")) > limit {
		return fmt.Errorf("search attribute %q must be up to %d characters", key, limit)
	}
	return nil
}

// avroSize is the length of value's single-object Avro encoding, which the
// Server measures memo limits on.
func avroSize(value avro.Value) (int, error) {
	frame, err := avro.EncodeValue(value)
	return len(frame), err
}

// UpsertSearchAttributes sets or removes indexed search attributes on the
// run, each with its type. Attributes the call doesn't name keep their
// values. List queries match the stored values by type, and a
// continue-as-new successor inherits them.
//
// The worker records the change with an upsert_search_attributes command,
// with attribute_types for each value, and the Server records
// SearchAttributesUpserted. Replay reads that event without sending the
// command again, and fails the workflow task with reason
// "search_attribute_value_mismatch" or "search_attribute_type_mismatch"
// when the workflow authors a different change at that point.
//
// Keys are 1 to 64 letters, digits, ".", "_", ":" and "-", and not an
// integer, and each key appears once. A string or keyword is at most 2,048
// characters and a list item at most 255, after trimming, and the
// constructors record an error for a longer value that UpsertSearchAttributes
// returns. A run holds at most 100 attributes and 65,536 bytes of them, and
// the Server refuses values that its registered attribute types or its
// configured byte limits don't accept.
func UpsertSearchAttributes(ctx Context, updates ...SearchAttributeUpdate) error {
	defer workflowcontext.Pause(ctx.state())()
	if len(updates) == 0 {
		return errors.New("search attribute upsert requires at least one update")
	}
	if len(updates) > maxMetadataKeys {
		return fmt.Errorf("search attribute upsert names %d keys, more than the %d a run holds", len(updates), maxMetadataKeys)
	}
	attributes := make(map[string]any, len(updates))
	types := make(map[string]string, len(updates))
	for _, update := range updates {
		if !searchAttributeKeyPattern.MatchString(update.key) || integerKeyPattern.MatchString(update.key) {
			return fmt.Errorf("search attribute key %q must be 1 to 64 letters, digits, \".\", \"_\", \":\" or \"-\", and not an integer", update.key)
		}
		if update.kind == "" && !update.removal {
			return fmt.Errorf("search attribute %q needs a typed update", update.key)
		}
		if update.err != nil {
			return update.err
		}
		if _, repeated := attributes[update.key]; repeated {
			return fmt.Errorf("search attribute %q appears more than once", update.key)
		}
		attributes[update.key] = update.value
		if !update.removal {
			types[update.key] = string(update.kind)
		}
	}
	return workflowcontext.UpsertMetadata(ctx.state(), workflowcontext.MetadataUpsert{Attributes: attributes, Types: types},
		workflowcontext.Caller())
}
