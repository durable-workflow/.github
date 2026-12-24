// Package avro implements the Durable Workflow Avro Value codec.
//
// Every Durable Workflow payload is one datum of the fixed recursive
// durable_workflow.protocol.Value schema, framed with Avro single-object
// encoding:
//
//	C3 01 || CRC-64-AVRO schema fingerprint (little-endian) || Avro datum
//
// The schema has eight branches: null, boolean, long, double, bytes, string,
// array and string-keyed map. The codec is hand-written against the Avro
// specification, uses only the standard library, and must reproduce the
// shared golden vectors byte for byte.
//
// The package has two layers:
//
//   - [Value] is the wire model. [EncodeValue] and [DecodeValue] convert
//     between a Value and its single-object frame; [EncodeBlob] and
//     [DecodeBlob] add the base64 text used in payload envelopes.
//   - [ValueOf], [Value.Decode] and [Value.Interface] map Go values to and from
//     a Value. [Marshal] and [Unmarshal] combine both layers.
//
// Decoding is bounded. A frame may decode to at most [DefaultMaxValues]
// values, counting each Value and each map key, and nest arrays and maps at
// most [MaxDepth] deep. An array or map block may not declare more items than
// the bytes left in the frame. [DecodeOptions] sets other limits for one
// decode, and payload.Codec carries them to clients and workers.
//
// Go values map as follows:
//
//   - bool and string encode as boolean and string. Strings must be valid
//     UTF-8. Non-nil byte slices encode as bytes, including empty byte slices.
//   - Signed integers encode as long. Unsigned integers encode as long when
//     they fit; values above math.MaxInt64 are refused, never wrapped.
//   - float32 and float64 encode as double. NaN and infinities are refused;
//     negative zero is preserved.
//   - Nil slices encode as null. Other non-nil slices and Go arrays encode as
//     Avro arrays.
//   - Maps with string keys encode as maps with keys in sorted order. Other
//     key types are refused; keys are never stringified.
//   - Structs encode as maps whose keys come from `json` struct tags, with the
//     same field-selection rules as encoding/json.
//   - time.Time encodes as an RFC 3339 string with its offset and nanoseconds.
//   - Decoding into an empty interface yields nil, bool, int64, float64,
//     string, []byte, []any or map[string]any. Integers are always int64.
//
// time.Duration requires an explicit conversion to a portable payload type.
package avro
