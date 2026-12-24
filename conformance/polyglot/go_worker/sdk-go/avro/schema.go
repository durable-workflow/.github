package avro

// SchemaJSON is the fixed durable_workflow.protocol.Value schema, byte for
// byte as published in schema/durable_workflow.protocol.Value.v1.avsc.
const SchemaJSON = `{"type":"record","name":"Value","namespace":"durable_workflow.protocol",` +
	`"fields":[{"name":"value","type":["null",` +
	`{"type":"record","name":"BooleanValue","fields":[{"name":"boolean","type":"boolean"}]},` +
	`{"type":"record","name":"LongValue","fields":[{"name":"long","type":"long"}]},` +
	`{"type":"record","name":"DoubleValue","fields":[{"name":"double","type":"double"}]},` +
	`{"type":"record","name":"BytesValue","fields":[{"name":"bytes","type":"bytes"}]},` +
	`{"type":"record","name":"StringValue","fields":[{"name":"string","type":"string"}]},` +
	`{"type":"record","name":"ArrayValue","fields":[{"name":"items",` +
	`"type":{"type":"array","items":"Value"}}]},` +
	`{"type":"record","name":"MapValue","fields":[{"name":"entries",` +
	`"type":{"type":"map","values":"Value"}}]}]}]}`

// SchemaFingerprint is the CRC-64-AVRO fingerprint of the Value schema's
// parsing canonical form, in the little-endian byte order written to frames.
var SchemaFingerprint = [8]byte{0xe2, 0xa3, 0x3d, 0xff, 0x55, 0x80, 0x22, 0x37}

// protectedValueFingerprint identifies the protected (encrypted) Value
// schema. Its frames are recognised and refused rather than misreported as
// an unknown schema.
var protectedValueFingerprint = [8]byte{0x0b, 0xa7, 0x0c, 0x3f, 0xd6, 0xc3, 0x11, 0xca}

// singleObjectMagic starts every Avro single-object frame.
var singleObjectMagic = [2]byte{0xc3, 0x01}

// frameHeaderLen is the length of the magic plus the fingerprint.
const frameHeaderLen = 10

// MaxDepth is the deepest nesting of arrays and maps the codec encodes, and
// the default nesting limit for decoding. Deeper values are refused, which
// bounds stack use on hostile input. [DecodeOptions.MaxDepth] can set a
// different decode limit.
const MaxDepth = 1024

// DefaultMaxValues is the default limit on the values one decode produces.
// It is the same in every Durable Workflow SDK. A frame of a few bytes per
// value could otherwise expand into millions of heap allocations.
const DefaultMaxValues = 1 << 20

// DecodeOptions bounds the work of decoding one binary Value frame. The zero
// value applies the defaults, which [DecodeValue], [DecodeBlob] and
// [Unmarshal] use. The limits apply to each decode call on its own.
type DecodeOptions struct {
	// MaxValues limits the values one frame may decode to. Each Value counts
	// once, whatever its kind: the top-level Value, every array item, and
	// every map value, nested ones included. Each map key counts once as
	// well. A frame over the limit is refused with CodeValueLimitExceeded.
	// Zero or a negative number selects DefaultMaxValues.
	MaxValues int
	// MaxDepth lowers the nesting limit for arrays and maps, counted as for
	// the package MaxDepth: a limit of n admits n nested arrays or maps. A
	// deeper frame is refused with CodeInvalidPayloadFraming. Zero, a
	// negative number, or a number above MaxDepth selects MaxDepth, since the
	// encoder never writes deeper Values. Setting 64 matches the Server's
	// limit for Avro JSON payloads. A lower limit also refuses deeper values
	// already recorded in workflow histories, so lower it only when no
	// recorded payload is that deep.
	MaxDepth int
}

func (o DecodeOptions) maxValues() int {
	if o.MaxValues <= 0 {
		return DefaultMaxValues
	}
	return o.MaxValues
}

func (o DecodeOptions) maxDepth() int {
	if o.MaxDepth <= 0 || o.MaxDepth > MaxDepth {
		return MaxDepth
	}
	return o.MaxDepth
}

// Union branch indexes of the Value schema, in schema order.
const (
	branchNull = iota
	branchBoolean
	branchLong
	branchDouble
	branchBytes
	branchString
	branchArray
	branchMap
	branchCount
)
