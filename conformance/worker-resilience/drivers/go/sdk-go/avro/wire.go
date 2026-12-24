package avro

import (
	"encoding/base64"
	"encoding/binary"
	"math"
	"strconv"
	"unicode/utf8"
)

// EncodeValue returns the single-object frame of v: the magic bytes, the
// schema fingerprint and the Avro binary datum.
//
// Maps are written as one block in sorted key order, so equal Values always
// produce identical bytes. NaN, infinities and invalid UTF-8 strings are
// refused.
func EncodeValue(v Value) ([]byte, error) {
	buf := make([]byte, 0, 64)
	buf = append(buf, singleObjectMagic[:]...)
	buf = append(buf, SchemaFingerprint[:]...)
	return appendValue(buf, v, "", 0)
}

// EncodeBlob returns the base64 text of v's single-object frame, as carried
// in a payload envelope's blob.
func EncodeBlob(v Value) (string, error) {
	frame, err := EncodeValue(v)
	if err != nil {
		return "", err
	}
	return base64.StdEncoding.EncodeToString(frame), nil
}

func appendValue(buf []byte, v Value, path string, depth int) ([]byte, error) {
	switch v.kind {
	case KindNull:
		return appendLong(buf, branchNull), nil
	case KindBoolean:
		buf = appendLong(buf, branchBoolean)
		if v.boolean {
			return append(buf, 1), nil
		}
		return append(buf, 0), nil
	case KindLong:
		return appendLong(appendLong(buf, branchLong), v.long), nil
	case KindDouble:
		if math.IsNaN(v.double) || math.IsInf(v.double, 0) {
			return nil, newError(CodeNonFiniteFloat, path, "Avro Value doubles must be finite")
		}
		buf = appendLong(buf, branchDouble)
		return binary.LittleEndian.AppendUint64(buf, math.Float64bits(v.double)), nil
	case KindBytes:
		buf = appendLong(appendLong(buf, branchBytes), int64(len(v.text)))
		return append(buf, v.text...), nil
	case KindString:
		if !utf8.ValidString(v.text) {
			return nil, newError(CodeInvalidUTF8String, path, "Avro Value strings must be valid UTF-8; use []byte for binary data")
		}
		buf = appendLong(appendLong(buf, branchString), int64(len(v.text)))
		return append(buf, v.text...), nil
	case KindArray:
		if depth >= MaxDepth {
			return nil, newError(CodeUnsupportedValueType, path, "nesting exceeds %d levels", MaxDepth)
		}
		buf = appendLong(buf, branchArray)
		if len(v.items) > 0 {
			buf = appendLong(buf, int64(len(v.items)))
			for i, item := range v.items {
				var err error
				if buf, err = appendValue(buf, item, indexPath(path, i), depth+1); err != nil {
					return nil, err
				}
			}
		}
		return append(buf, 0), nil
	case KindMap:
		if depth >= MaxDepth {
			return nil, newError(CodeUnsupportedValueType, path, "nesting exceeds %d levels", MaxDepth)
		}
		buf = appendLong(buf, branchMap)
		if len(v.entries) > 0 {
			buf = appendLong(buf, int64(len(v.entries)))
			for _, entry := range v.entries {
				keyPath := keyPath(path, entry.Key)
				if !utf8.ValidString(entry.Key) {
					return nil, newError(CodeInvalidUTF8String, keyPath, "Avro Value map keys must be valid UTF-8")
				}
				buf = appendLong(buf, int64(len(entry.Key)))
				buf = append(buf, entry.Key...)
				var err error
				if buf, err = appendValue(buf, entry.Value, keyPath, depth+1); err != nil {
					return nil, err
				}
			}
		}
		return append(buf, 0), nil
	default:
		return nil, newError(CodeUnsupportedValueType, path, "invalid Value kind %d", v.kind)
	}
}

// appendLong appends the zig-zag variable-length encoding of an Avro long.
func appendLong(buf []byte, n int64) []byte {
	return binary.AppendUvarint(buf, uint64(n<<1)^uint64(n>>63))
}

// DecodeValue decodes one single-object frame with the default
// [DecodeOptions].
//
// The frame must start with the Avro single-object magic and the Value schema
// fingerprint, hold exactly one well-formed datum, and end there. Decoded
// doubles must be finite and strings and map keys valid UTF-8. Every failure
// is an *Error; malformed bytes report CodeInvalidPayloadFraming, and a datum
// over the decode limits reports CodeValueLimitExceeded or
// CodeBlockCountExceedsInput.
func DecodeValue(frame []byte) (Value, error) {
	return DecodeOptions{}.DecodeValue(frame)
}

// DecodeBlob decodes the strict standard base64 text of a single-object
// frame, as carried in a payload envelope's blob, with the default
// [DecodeOptions].
func DecodeBlob(blob string) (Value, error) {
	return DecodeOptions{}.DecodeBlob(blob)
}

// DecodeValue decodes one single-object frame as the package DecodeValue
// does, within o's limits.
func (o DecodeOptions) DecodeValue(frame []byte) (Value, error) {
	if len(frame) < frameHeaderLen || frame[0] != singleObjectMagic[0] || frame[1] != singleObjectMagic[1] {
		return Value{}, framingError("expected Avro single-object magic c301")
	}
	fingerprint := [8]byte(frame[2:frameHeaderLen])
	switch fingerprint {
	case SchemaFingerprint:
	case protectedValueFingerprint:
		return Value{}, newError(CodePayloadEnvelopeUnsupported, "", "protected Value frames are not supported by this codec")
	default:
		return Value{}, newError(CodeUnsupportedPayloadSchema, "", "unknown CRC-64-AVRO fingerprint %x", fingerprint[:])
	}
	d := decoder{data: frame[frameHeaderLen:], maxValues: o.maxValues(), maxDepth: o.maxDepth()}
	v, err := d.value(0)
	if err != nil {
		return Value{}, err
	}
	if rest := len(d.data) - d.pos; rest != 0 {
		return Value{}, framingError("%d trailing bytes after Avro Value datum", rest)
	}
	return v, nil
}

// DecodeBlob decodes the strict standard base64 text of a single-object
// frame as the package DecodeBlob does, within o's limits.
func (o DecodeOptions) DecodeBlob(blob string) (Value, error) {
	if blob == "" {
		return Value{}, framingError("Avro payload is empty")
	}
	frame, err := base64.StdEncoding.Strict().DecodeString(blob)
	if err != nil {
		return Value{}, framingError("payload blob is not strict base64 Avro single-object bytes: %v", err)
	}
	// Strict decoding still skips line breaks; a blob is only the canonical text.
	if base64.StdEncoding.EncodeToString(frame) != blob {
		return Value{}, framingError("payload blob is not canonical base64 Avro single-object bytes")
	}
	return o.DecodeValue(frame)
}

// Unmarshal decodes a single-object frame within o's limits into the Go
// value out points to, as the package Unmarshal does.
func (o DecodeOptions) Unmarshal(frame []byte, out any) error {
	value, err := o.DecodeValue(frame)
	if err != nil {
		return err
	}
	return value.Decode(out)
}

// decoder reads one datum. Its value count and limits belong to a single
// decode call. DecodeProtectedValue reads only longs and lengths, so its
// zero limits are never consulted.
type decoder struct {
	data      []byte
	pos       int
	values    int
	maxValues int
	maxDepth  int
}

var errTruncated = framingError("truncated Avro Value datum")

func (d *decoder) remaining() int { return len(d.data) - d.pos }

func (d *decoder) long() (int64, error) {
	var x uint64
	for shift := uint(0); shift < 70; shift += 7 {
		if d.pos >= len(d.data) {
			return 0, errTruncated
		}
		b := d.data[d.pos]
		d.pos++
		if shift == 63 && b > 1 {
			return 0, framingError("Avro long exceeds 64 bits")
		}
		x |= uint64(b&0x7f) << shift
		if b < 0x80 {
			return int64(x>>1) ^ -int64(x&1), nil
		}
	}
	return 0, framingError("Avro long exceeds 64 bits")
}

// length reads a bytes or string length and checks it against the input.
func (d *decoder) length() (int, error) {
	n, err := d.long()
	if err != nil {
		return 0, err
	}
	if n < 0 {
		return 0, framingError("negative Avro length %d", n)
	}
	if n > int64(d.remaining()) {
		return 0, errTruncated
	}
	return int(n), nil
}

// blockCount reads an array or map block header. A negative count is
// followed by the block's byte size, as the Avro specification allows; size
// is that declared size, or -1 when the header has none. The caller must
// check the declared size with endBlock once the block's items are decoded.
//
// Every array item and map entry of the Value schema occupies at least one
// byte, its union branch, so a count beyond the bytes left cannot be honest.
// It is refused here with CodeBlockCountExceedsInput, before it can drive an
// allocation or a decode loop. A count that disagrees with its declared byte
// size fails endBlock as framing. Checking each count and size against the
// bytes left also keeps it within the platform int.
func (d *decoder) blockCount() (count, size int, err error) {
	n, err := d.long()
	if err != nil {
		return 0, -1, err
	}
	size = -1
	if n < 0 {
		if n == math.MinInt64 {
			return 0, -1, framingError("invalid Avro block count")
		}
		n = -n
		declared, err := d.long()
		if err != nil {
			return 0, -1, err
		}
		if declared < 0 {
			return 0, -1, framingError("negative Avro block size %d", declared)
		}
		if declared > int64(d.remaining()) {
			return 0, -1, framingError("Avro block size %d exceeds the %d remaining bytes", declared, d.remaining())
		}
		size = int(declared)
	}
	if n > int64(d.remaining()) {
		return 0, -1, newError(CodeBlockCountExceedsInput, "", "Avro block count %d exceeds the %d remaining bytes", n, d.remaining())
	}
	return int(n), size, nil
}

// endBlock checks that a block with a declared byte size, which started at
// offset start, consumed exactly that many bytes.
func (d *decoder) endBlock(start, size int) error {
	if size >= 0 && d.pos-start != size {
		return framingError("Avro block declared %d bytes but its items used %d", size, d.pos-start)
	}
	return nil
}

// count records one more decoded value and refuses it past the limit.
func (d *decoder) count() error {
	d.values++
	if d.values > d.maxValues {
		return newError(CodeValueLimitExceeded, "", "Avro Value datum holds more than %d values", d.maxValues)
	}
	return nil
}

func (d *decoder) value(depth int) (Value, error) {
	if err := d.count(); err != nil {
		return Value{}, err
	}
	branch, err := d.long()
	if err != nil {
		return Value{}, err
	}
	switch branch {
	case branchNull:
		return Value{}, nil
	case branchBoolean:
		if d.remaining() < 1 {
			return Value{}, errTruncated
		}
		b := d.data[d.pos]
		d.pos++
		if b > 1 {
			return Value{}, framingError("invalid Avro boolean byte %#x", b)
		}
		return Bool(b == 1), nil
	case branchLong:
		n, err := d.long()
		if err != nil {
			return Value{}, err
		}
		return Long(n), nil
	case branchDouble:
		if d.remaining() < 8 {
			return Value{}, errTruncated
		}
		f := math.Float64frombits(binary.LittleEndian.Uint64(d.data[d.pos:]))
		d.pos += 8
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return Value{}, framingError("Avro Value doubles must be finite")
		}
		return Double(f), nil
	case branchBytes:
		n, err := d.length()
		if err != nil {
			return Value{}, err
		}
		v := Value{kind: KindBytes, text: string(d.data[d.pos : d.pos+n])}
		d.pos += n
		return v, nil
	case branchString:
		s, err := d.text()
		if err != nil {
			return Value{}, err
		}
		return String(s), nil
	case branchArray:
		return d.array(depth)
	case branchMap:
		return d.mapValue(depth)
	default:
		return Value{}, framingError("invalid Value union branch %d", branch)
	}
}

func (d *decoder) text() (string, error) {
	n, err := d.length()
	if err != nil {
		return "", err
	}
	s := string(d.data[d.pos : d.pos+n])
	d.pos += n
	if !utf8.ValidString(s) {
		return "", framingError("Avro Value string is not valid UTF-8")
	}
	return s, nil
}

func (d *decoder) array(depth int) (Value, error) {
	if depth >= d.maxDepth {
		return Value{}, framingError("Avro Value nesting exceeds %d levels", d.maxDepth)
	}
	items := []Value{}
	for {
		n, size, err := d.blockCount()
		if err != nil {
			return Value{}, err
		}
		if n == 0 {
			return Value{kind: KindArray, items: items}, nil
		}
		start := d.pos
		for range n {
			item, err := d.value(depth + 1)
			if err != nil {
				return Value{}, err
			}
			items = append(items, item)
		}
		if err := d.endBlock(start, size); err != nil {
			return Value{}, err
		}
	}
}

func (d *decoder) mapValue(depth int) (Value, error) {
	if depth >= d.maxDepth {
		return Value{}, framingError("Avro Value nesting exceeds %d levels", d.maxDepth)
	}
	entries := []Entry{}
	index := map[string]int{}
	for {
		n, size, err := d.blockCount()
		if err != nil {
			return Value{}, err
		}
		if n == 0 {
			return mapFromEntries(entries), nil
		}
		start := d.pos
		for range n {
			if err := d.count(); err != nil {
				return Value{}, err
			}
			key, err := d.text()
			if err != nil {
				return Value{}, err
			}
			item, err := d.value(depth + 1)
			if err != nil {
				return Value{}, err
			}
			// A repeated key keeps its last value, as the other SDKs'
			// Avro readers do.
			if i, seen := index[key]; seen {
				entries[i].Value = item
				continue
			}
			index[key] = len(entries)
			entries = append(entries, Entry{Key: key, Value: item})
		}
		if err := d.endBlock(start, size); err != nil {
			return Value{}, err
		}
	}
}

func indexPath(path string, i int) string {
	return path + "[" + strconv.Itoa(i) + "]"
}

func keyPath(path, key string) string {
	return path + "." + key
}
