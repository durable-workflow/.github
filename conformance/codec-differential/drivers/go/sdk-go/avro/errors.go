package avro

import "fmt"

// Code is a stable, language-neutral codec failure code. The same codes are
// used by the other Durable Workflow SDKs.
type Code string

const (
	// CodeInvalidPayloadFraming reports bytes that are not one complete,
	// well-formed Value datum in a single-object frame.
	CodeInvalidPayloadFraming Code = "invalid_payload_framing"
	// CodeUnsupportedPayloadSchema reports a frame whose schema fingerprint
	// is not a known Value schema.
	CodeUnsupportedPayloadSchema Code = "unsupported_payload_schema"
	// CodePayloadEnvelopeUnsupported reports a protected (encrypted) Value
	// frame, which this codec does not open.
	CodePayloadEnvelopeUnsupported Code = "payload_envelope_unsupported"
	// CodeIntegerOverflow reports an integer outside the signed 64-bit range,
	// or a long that does not fit the Go destination type.
	CodeIntegerOverflow Code = "integer_overflow"
	// CodeNonFiniteFloat reports NaN or an infinity.
	CodeNonFiniteFloat Code = "non_finite_float"
	// CodeInvalidUTF8String reports a string that is not valid UTF-8.
	CodeInvalidUTF8String Code = "invalid_utf8_string"
	// CodeInvalidMapKey reports a map whose keys are not strings.
	CodeInvalidMapKey Code = "invalid_map_key"
	// CodeUnsupportedValueType reports a Go type, or a Value-to-Go
	// conversion, that has no mapping.
	CodeUnsupportedValueType Code = "unsupported_value_type"
	// CodeUnknownField reports a map key with no matching struct field when
	// decoding in strict mode.
	CodeUnknownField Code = "unknown_field"
	// CodeValueLimitExceeded reports a frame that decodes to more values than
	// DecodeOptions.MaxValues allows.
	CodeValueLimitExceeded Code = "avro_value_limit_exceeded"
	// CodeBlockCountExceedsInput reports an array or map block whose item
	// count is larger than the bytes left in the frame, or than the block's
	// declared byte size. Every item takes at least one byte, so the frame is
	// refused before the count can drive an allocation.
	CodeBlockCountExceedsInput Code = "avro_block_count_exceeds_input"
)

// Error is the error type returned by every function in this package.
//
// Path locates the failing element inside a nested value, for example
// `.items[2].name`; it is empty at the top level.
type Error struct {
	Code    Code
	Path    string
	Message string
}

func (e *Error) Error() string {
	if e.Path == "" {
		return fmt.Sprintf("%s: %s", e.Code, e.Message)
	}
	return fmt.Sprintf("%s: %s: %s", e.Code, e.Path, e.Message)
}

// Is reports whether target is an *Error with the same Code, so callers can
// write errors.Is(err, &avro.Error{Code: avro.CodeInvalidPayloadFraming}).
func (e *Error) Is(target error) bool {
	t, ok := target.(*Error)
	return ok && t.Code == e.Code
}

func newError(code Code, path, format string, args ...any) *Error {
	return &Error{Code: code, Path: path, Message: fmt.Sprintf(format, args...)}
}

func framingError(format string, args ...any) *Error {
	return newError(CodeInvalidPayloadFraming, "", format, args...)
}
