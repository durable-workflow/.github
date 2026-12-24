package failure

import (
	"bytes"
	"encoding/json"
	"regexp"
	"strconv"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
)

// Server #1477: the portable v1 cause list on a remote activity failure.
const (
	// ReaderCapability is the flat registration capability of a workflow
	// worker that preserves and presents a retained cause list.
	ReaderCapability = "activity_failure_cause_chain_reader"
	// ReasonInvalid is the 422 refusal of a list the Server cannot admit.
	ReasonInvalid = "invalid_activity_failure_causes"
	// ReasonReaderUnavailable is the 409 refusal of a list that no workflow
	// worker on the queue could read.
	ReasonReaderUnavailable = "activity_failure_causes_reader_unavailable"
	// ReasonReaderRequired is the 409 refusal of a history page that
	// retains a list to a worker that did not register as a reader.
	ReasonReaderRequired = "activity_failure_causes_reader_required"

	maxCauses       = 8
	maxEncodedBytes = 16384
	maxTypeBytes    = 128
	maxMessageBytes = 2048
	// A longer or cyclic wrap chain stops collection.
	chainLimit = 64
)

// Cause is one portable cause record.
type Cause struct {
	Type    string `json:"type"`
	Message string `json:"message"`
}

// Bounds are the advertised v1 limits. The zero value sends no list.
type Bounds struct {
	MaxCauses       int
	MaxEncodedBytes int
	MaxTypeBytes    int
	MaxMessageBytes int
}

// Enabled reports whether the Server advertised a usable v1 descriptor.
func (bounds Bounds) Enabled() bool {
	return bounds.MaxCauses > 0 && bounds.MaxEncodedBytes > 0 && bounds.MaxTypeBytes > 0 && bounds.MaxMessageBytes > 0
}

var positiveInteger = regexp.MustCompile(`^[1-9][0-9]*$`)

// ParseBounds reads the activity_failure_cause_chain descriptor from a
// server_capabilities member. An absent, malformed or other-version
// descriptor returns the zero Bounds. A descriptor can narrow the v1 bounds
// but never raise them.
func ParseBounds(raw json.RawMessage) Bounds {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var descriptor map[string]any
	if len(raw) == 0 || decoder.Decode(&descriptor) != nil || descriptor == nil {
		return Bounds{}
	}
	if version, _ := descriptor["version"].(json.Number); version != "1" {
		return Bounds{}
	}
	bound := func(name string, limit int) int {
		number, _ := descriptor[name].(json.Number)
		if !positiveInteger.MatchString(string(number)) {
			return 0
		}
		value, err := strconv.Atoi(string(number))
		if err != nil { // Beyond int: the v1 bound applies.
			return limit
		}
		return min(value, limit)
	}
	bounds := Bounds{
		MaxCauses:       bound("max_causes", maxCauses),
		MaxEncodedBytes: bound("max_encoded_bytes", maxEncodedBytes),
		MaxTypeBytes:    bound("max_type_bytes", maxTypeBytes),
		MaxMessageBytes: bound("max_message_bytes", maxMessageBytes),
	}
	if !bounds.Enabled() {
		return Bounds{}
	}
	return bounds
}

// PortableChain returns the consecutive *FailureCause links directly below
// the innermost ApplicationError in err, immediate cause first. It stops at
// the first other link, including any error that unwraps to several errors,
// and at a repeated link.
func PortableChain(err error) []Cause {
	classified, _ := ClassifyApplication(err)
	if classified == nil {
		return nil
	}
	var chain []Cause
	seen := map[*durableworkflow.FailureCause]bool{}
	for next := classified.Cause; len(chain) < chainLimit; {
		cause, ok := next.(*durableworkflow.FailureCause)
		if !ok || cause == nil || seen[cause] {
			break
		}
		seen[cause] = true
		chain = append(chain, Cause{Type: cause.Type, Message: cause.Message})
		next = cause.Cause
	}
	return chain
}

// Bound returns the longest admissible prefix of chain, or nil when it is
// empty. It stops at and excludes the first cause the Server would refuse,
// and before the first cause that would push the compact JSON list past the
// advertised size. Strings are never trimmed or truncated.
func Bound(chain []Cause, bounds Bounds) []Cause {
	if !bounds.Enabled() {
		return nil
	}
	var list []Cause
	encoded := len("[]")
	for _, cause := range chain {
		if len(list) == bounds.MaxCauses ||
			!representable(cause.Type, bounds.MaxTypeBytes) || !representable(cause.Message, bounds.MaxMessageBytes) {
			break
		}
		size := EncodedSize(cause)
		if len(list) > 0 {
			size++ // The separating comma.
		}
		if encoded+size > bounds.MaxEncodedBytes {
			break
		}
		encoded += size
		list = append(list, cause)
	}
	return list
}

// EncodedSize is the compact JSON size of one record as the Server measures
// it: literal non-ASCII text, solidus and U+2028/U+2029, short escapes for
// quote, backslash, \b, \f, \n, \r and \t, and \u00XX for other control
// characters. Go's encoder escapes more, so its length is not used.
func EncodedSize(cause Cause) int {
	return len(`{"type":"","message":""}`) + stringContentsSize(cause.Type) + stringContentsSize(cause.Message)
}

func stringContentsSize(value string) int {
	size := len(value)
	for _, char := range value {
		switch char {
		case '"', '\\', '\b', '\f', '\n', '\r', '\t':
			size++
		default:
			if char < 0x20 {
				size += 5
			}
		}
	}
	return size
}

func representable(text string, maximumBytes int) bool {
	if len(text) > maximumBytes || !utf8.ValidString(text) {
		return false
	}
	blank := true
	for _, char := range text {
		if char == 0 {
			return false
		}
		blank = blank && serverTrimmed(char)
	}
	return !blank
}

// serverTrimmed reports whether the Server strips char before deciding that
// a string is blank: Laravel's Str::trim set, pinned by the Server's
// laravel_trim. It is narrower and wider than unicode.IsSpace in places.
func serverTrimmed(char rune) bool {
	switch {
	case char == 0, char >= '\t' && char <= '\r', char == ' ',
		char == 0x85, char == 0xa0, char == 0xad, char == 0x34f, char == 0x61c,
		char == 0x115f, char == 0x1160, char == 0x1680, char == 0x17b4, char == 0x17b5, char == 0x180e,
		char >= 0x2000 && char <= 0x200f, char == 0x2028, char == 0x2029, char == 0x202f, char == 0x205f,
		char >= 0x2060 && char <= 0x2065, char >= 0x206a && char <= 0x206f,
		char == 0x2800, char == 0x3000, char == 0x3164, char == 0xfeff, char == 0xffa0,
		char == 0x1d159, char >= 0x1d173 && char <= 0x1d17a, char == 0xe0020:
		return true
	}
	return false
}
