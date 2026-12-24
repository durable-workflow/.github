// Package avrojson converts one payload between single-object binary Avro and
// the Avro JSON form of the fixed Value schema (server#1598).
//
// Binary Avro stays the SDK's payload codec. An opted-in client may send a
// payload as {"codec":"avro-json","value":<datum>} where the Server
// advertises it, and an opted-in worker may receive one:
//
//   - [Datum] turns a base64 binary frame into an Avro JSON datum;
//   - [Transcode] reads Avro JSON text the way the Server does and returns
//     the base64 frame;
//   - [Normalize] replaces every Avro JSON envelope in a Server answer with
//     its binary envelope.
//
// Both directions keep each map's entries in the order they arrive, as the
// Server does from version 2 of its projection descriptors (server#1794), so
// a frame converted to Avro JSON and back is the same bytes. Values keep an
// exact signed 64-bit long, a finite double that keeps -0.0, and bytes as
// code points U+0000 to U+00FF. The codec is checked against the Server's
// shared vectors.
package avrojson

import (
	"encoding/base64"
	"encoding/binary"
	"math"
	"regexp"
	"strconv"
	"unicode/utf16"
	"unicode/utf8"

	"go.durable-workflow.com/sdk/avro"
)

const (
	// Codec is the envelope codec of an Avro JSON payload.
	Codec = "avro-json"
	// BinaryCodec is the envelope codec of a binary Avro payload.
	BinaryCodec = "avro"
	// MaxDepth is the deepest Value nesting the Server converts.
	MaxDepth = 64
	// MaxValues is the most Values one payload may hold.
	MaxValues = 16384
)

const namespace = "durable_workflow.protocol."

// The single-object frame: the magic, the Value schema fingerprint, then the
// datum, whose union branches follow the schema order.
var singleObjectMagic = [2]byte{0xc3, 0x01}

const frameHeaderLen = len(singleObjectMagic) + len(avro.SchemaFingerprint)

const (
	branchNull = iota
	branchBoolean
	branchLong
	branchDouble
	branchBytes
	branchString
	branchArray
	branchMap
)

// appendLong appends the zig-zag variable-length encoding of an Avro long.
func appendLong(buf []byte, n int64) []byte {
	return binary.AppendUvarint(buf, uint64(n<<1)^uint64(n>>63))
}

// branchFields maps each fully qualified union branch to its record field.
var branchFields = map[string]string{
	namespace + "BooleanValue": "boolean",
	namespace + "LongValue":    "long",
	namespace + "DoubleValue":  "double",
	namespace + "BytesValue":   "bytes",
	namespace + "StringValue":  "string",
	namespace + "ArrayValue":   "items",
	namespace + "MapValue":     "entries",
}

var (
	jsonNumber = regexp.MustCompile(`^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?$`)
	jsonLong   = regexp.MustCompile(`^-?(?:0|[1-9][0-9]*)$`)
)

// Error reports an Avro JSON datum that is not one valid Value. Code uses the
// Server's vector error names: invalid_datum, duplicate_map_key,
// invalid_long, invalid_double, invalid_bytes, depth_limit, value_limit,
// input_size or output_size.
type Error struct {
	Code string
}

func (err *Error) Error() string { return "invalid_avro_json: " + err.Code }

func refuse(code string) error { return &Error{Code: code} }

// Datum returns the Avro JSON datum of one base64 binary Value frame. The
// text escapes every non-ASCII character, so its length bounds every JSON
// encoder's.
//
// Map members are written in the frame's entry order, so [Transcode] of the
// datum gives back the same frame byte for byte, whatever order its writer
// chose. It fails for a frame that is not one complete plain Value (a
// protected frame included), a non-finite double, a map that repeats a key,
// or a Value over the Server's depth or count bounds. A caller then keeps the
// binary envelope.
func Datum(blob string) ([]byte, error) {
	// The Value codec checks the frame: magic, fingerprint, lengths, block
	// sizes, UTF-8, finite doubles and no trailing bytes.
	if _, err := avro.DecodeBlob(blob); err != nil {
		return nil, err
	}
	frame, err := base64.StdEncoding.Strict().DecodeString(blob)
	if err != nil || len(frame) < frameHeaderLen {
		return nil, refuse("invalid_datum")
	}
	writer := datumWriter{data: frame[frameHeaderLen:], left: MaxValues, buf: make([]byte, 0, len(blob))}
	if err := writer.value(0); err != nil {
		return nil, err
	}
	return writer.buf, nil
}

// datumWriter reads a checked binary datum and writes its Avro JSON form in
// the datum's own order.
type datumWriter struct {
	data []byte
	pos  int
	buf  []byte
	left int
}

func (w *datumWriter) value(depth int) error {
	if depth > MaxDepth {
		return refuse("depth_limit")
	}
	w.left--
	if w.left < 0 {
		return refuse("value_limit")
	}
	branch, err := w.long()
	if err != nil {
		return err
	}
	switch branch {
	case branchNull:
		w.buf = append(w.buf, `{"value":null}`...)
		return nil
	case branchBoolean:
		octet, err := w.take(1)
		if err != nil {
			return err
		}
		w.open("BooleanValue", "boolean")
		w.buf = strconv.AppendBool(w.buf, octet[0] == 1)
	case branchLong:
		n, err := w.long()
		if err != nil {
			return err
		}
		w.open("LongValue", "long")
		w.buf = strconv.AppendInt(w.buf, n, 10)
	case branchDouble:
		octets, err := w.take(8)
		if err != nil {
			return err
		}
		w.open("DoubleValue", "double")
		w.buf = appendDouble(w.buf, math.Float64frombits(binary.LittleEndian.Uint64(octets)))
	case branchBytes:
		octets, err := w.text()
		if err != nil {
			return err
		}
		w.open("BytesValue", "bytes")
		runes := make([]rune, len(octets))
		for i, octet := range octets {
			runes[i] = rune(octet)
		}
		w.buf = appendString(w.buf, string(runes))
	case branchString:
		text, err := w.text()
		if err != nil {
			return err
		}
		w.open("StringValue", "string")
		w.buf = appendString(w.buf, string(text))
	case branchArray:
		w.open("ArrayValue", "items")
		w.buf = append(w.buf, '[')
		first := true
		err := w.blocks(func() error {
			if !first {
				w.buf = append(w.buf, ',')
			}
			first = false
			return w.value(depth + 1)
		})
		if err != nil {
			return err
		}
		w.buf = append(w.buf, ']')
	case branchMap:
		w.open("MapValue", "entries")
		w.buf = append(w.buf, '{')
		seen := map[string]bool{}
		err := w.blocks(func() error {
			key, err := w.text()
			if err != nil {
				return err
			}
			if seen[string(key)] {
				// The Value codec keeps the last value; JSON cannot hold
				// the repeated member, so the frame stays binary.
				return refuse("duplicate_map_key")
			}
			if len(seen) > 0 {
				w.buf = append(w.buf, ',')
			}
			seen[string(key)] = true
			w.buf = appendString(w.buf, string(key))
			w.buf = append(w.buf, ':')
			return w.value(depth + 1)
		})
		if err != nil {
			return err
		}
		w.buf = append(w.buf, '}')
	default:
		return refuse("invalid_datum")
	}
	w.buf = append(w.buf, "}}}"...)
	return nil
}

// blocks calls item once for each item of an array or map, across every
// block. A negative block count is followed by the block's byte size.
func (w *datumWriter) blocks(item func() error) error {
	for {
		count, err := w.long()
		if err != nil {
			return err
		}
		if count == 0 {
			return nil
		}
		if count < 0 {
			if count == math.MinInt64 {
				return refuse("invalid_datum")
			}
			count = -count
			if _, err := w.long(); err != nil {
				return err
			}
		}
		for range count {
			if err := item(); err != nil {
				return err
			}
		}
	}
}

func (w *datumWriter) long() (int64, error) {
	n, size := binary.Uvarint(w.data[w.pos:])
	if size <= 0 {
		return 0, refuse("invalid_datum")
	}
	w.pos += size
	return int64(n>>1) ^ -int64(n&1), nil
}

func (w *datumWriter) take(n int) ([]byte, error) {
	if n < 0 || n > len(w.data)-w.pos {
		return nil, refuse("invalid_datum")
	}
	out := w.data[w.pos : w.pos+n]
	w.pos += n
	return out, nil
}

// text reads a length-prefixed bytes, string or map key.
func (w *datumWriter) text() ([]byte, error) {
	n, err := w.long()
	if err != nil || n < 0 || n > int64(len(w.data)-w.pos) {
		return nil, refuse("invalid_datum")
	}
	return w.take(int(n))
}

func (w *datumWriter) open(branch, field string) {
	w.buf = append(w.buf, `{"value":{"`+namespace+branch+`":{"`+field+`":`...)
}

// appendDouble writes the shortest decimal that reads back to f, keeping the
// sign of -0.0.
func appendDouble(buf []byte, f float64) []byte {
	start := len(buf)
	buf = strconv.AppendFloat(buf, f, 'g', -1, 64)
	for _, c := range buf[start:] {
		if c == '.' || c == 'e' {
			return buf
		}
	}
	return append(buf, ".0"...)
}

const hexDigits = "0123456789abcdef"

// appendString writes s as a JSON string with ASCII escapes only.
func appendString(buf []byte, s string) []byte {
	buf = append(buf, '"')
	for _, r := range s {
		switch {
		case r == '"':
			buf = append(buf, `\"`...)
		case r == '\\':
			buf = append(buf, `\\`...)
		case r == '\n':
			buf = append(buf, `\n`...)
		case r == '\r':
			buf = append(buf, `\r`...)
		case r == '\t':
			buf = append(buf, `\t`...)
		case r >= 0x20 && r < 0x7f:
			buf = append(buf, byte(r))
		case r > 0xffff:
			high, low := utf16.EncodeRune(r)
			buf = appendEscape(appendEscape(buf, high), low)
		default:
			buf = appendEscape(buf, r)
		}
	}
	return append(buf, '"')
}

func appendEscape(buf []byte, r rune) []byte {
	return append(buf, '\\', 'u', hexDigits[r>>12&0xf], hexDigits[r>>8&0xf], hexDigits[r>>4&0xf], hexDigits[r&0xf])
}

// Transcode reads one Avro JSON Value datum and returns its base64 frame. It
// follows the Server's reader: one fixed-shape datum, JSON whitespace only,
// duplicate names refused, an exact decimal long, a finite double and bytes
// code points up to U+00FF. A positive maxPayloadBytes bounds the datum text
// and the base64 frame.
//
// Each map's entries are written in the order its JSON members arrive, as
// the Server stores an Avro JSON map, so a datum projected from a stored
// frame converts back to that frame byte for byte. Maps written in UTF-8 key
// order give the frame [avro.EncodeBlob] writes.
func Transcode(text []byte, maxPayloadBytes int) (string, error) {
	if maxPayloadBytes > 0 && len(text) > maxPayloadBytes {
		return "", refuse("input_size")
	}
	r := reader{text: text, left: MaxValues}
	frame := make([]byte, 0, frameHeaderLen+len(text)/4)
	frame = append(frame, singleObjectMagic[:]...)
	frame = append(frame, avro.SchemaFingerprint[:]...)
	frame, err := r.value(frame, 0)
	if err != nil {
		return "", err
	}
	if _, more := r.peek(); more {
		return "", refuse("invalid_datum")
	}
	// The Value codec reads the frame back, as every reader will.
	if _, err := avro.DecodeValue(frame); err != nil {
		return "", refuse("invalid_datum")
	}
	blob := base64.StdEncoding.EncodeToString(frame)
	if maxPayloadBytes > 0 && len(blob) > maxPayloadBytes {
		return "", refuse("output_size")
	}
	return blob, nil
}

// reader is a fixed-shape cursor with one recursion step per Value, as the
// Server reads. It appends each Value's binary datum as it reads it.
type reader struct {
	text []byte
	pos  int
	left int
}

func (r *reader) value(out []byte, depth int) ([]byte, error) {
	if depth > MaxDepth {
		return nil, refuse("depth_limit")
	}
	if r.left == 0 {
		return nil, refuse("value_limit")
	}
	r.left--
	if err := r.expect('{'); err != nil {
		return nil, err
	}
	if err := r.field("value"); err != nil {
		return nil, err
	}
	if r.literal("null") {
		out = appendLong(out, branchNull)
	} else {
		var err error
		if out, err = r.branch(out, depth); err != nil {
			return nil, err
		}
		if err := r.expect('}'); err != nil {
			return nil, err
		}
	}
	if err := r.expect('}'); err != nil {
		return nil, err
	}
	return out, nil
}

func (r *reader) branch(out []byte, depth int) ([]byte, error) {
	if err := r.expect('{'); err != nil {
		return nil, err
	}
	name, err := r.string()
	if err != nil {
		return nil, err
	}
	field, known := branchFields[name]
	if !known {
		return nil, refuse("invalid_datum")
	}
	if err := r.expect(':'); err != nil {
		return nil, err
	}
	if err := r.expect('{'); err != nil {
		return nil, err
	}
	if err := r.field(field); err != nil {
		return nil, err
	}
	switch field {
	case "boolean":
		switch {
		case r.literal("true"):
			out = append(appendLong(out, branchBoolean), 1)
		case r.literal("false"):
			out = append(appendLong(out, branchBoolean), 0)
		default:
			return nil, refuse("invalid_datum")
		}
	case "long":
		token := r.number()
		if !jsonLong.Match(token) {
			return nil, refuse("invalid_long")
		}
		n, err := strconv.ParseInt(string(token), 10, 64)
		if err != nil {
			return nil, refuse("invalid_long")
		}
		out = appendLong(appendLong(out, branchLong), n)
	case "double":
		token := r.number()
		if !jsonNumber.Match(token) {
			return nil, refuse("invalid_double")
		}
		// An underflow reads as a signed zero without an error.
		f, err := strconv.ParseFloat(string(token), 64)
		if err != nil {
			return nil, refuse("invalid_double")
		}
		out = binary.LittleEndian.AppendUint64(appendLong(out, branchDouble), math.Float64bits(f))
	case "bytes":
		text, err := r.string()
		if err != nil {
			return nil, err
		}
		octets := make([]byte, 0, len(text))
		for _, c := range text {
			if c > 0xff {
				return nil, refuse("invalid_bytes")
			}
			octets = append(octets, byte(c))
		}
		out = append(appendLong(appendLong(out, branchBytes), int64(len(octets))), octets...)
	case "string":
		text, err := r.string()
		if err != nil {
			return nil, err
		}
		out = append(appendLong(appendLong(out, branchString), int64(len(text))), text...)
	case "items":
		if out, err = r.array(appendLong(out, branchArray), depth+1); err != nil {
			return nil, err
		}
	default:
		if out, err = r.mapValue(appendLong(out, branchMap), depth+1); err != nil {
			return nil, err
		}
	}
	if err := r.expect('}'); err != nil {
		return nil, err
	}
	return out, nil
}

// block appends one Avro block of count items held in body, then the end
// marker. An empty array or map is the end marker alone.
func block(out []byte, count int, body []byte) []byte {
	if count > 0 {
		out = append(appendLong(out, int64(count)), body...)
	}
	return append(out, 0)
}

func (r *reader) array(out []byte, depth int) ([]byte, error) {
	if err := r.expect('['); err != nil {
		return nil, err
	}
	var body []byte
	count := 0
	if !r.take(']') {
		for {
			var err error
			if body, err = r.value(body, depth); err != nil {
				return nil, err
			}
			count++
			if r.take(']') {
				break
			}
			if err := r.expect(','); err != nil {
				return nil, err
			}
		}
	}
	return block(out, count, body), nil
}

// mapValue writes the map's entries in member order.
func (r *reader) mapValue(out []byte, depth int) ([]byte, error) {
	if err := r.expect('{'); err != nil {
		return nil, err
	}
	var body []byte
	keys := map[string]bool{}
	if !r.take('}') {
		for {
			key, err := r.string()
			if err != nil {
				return nil, err
			}
			if keys[key] {
				return nil, refuse("duplicate_map_key")
			}
			keys[key] = true
			if err := r.expect(':'); err != nil {
				return nil, err
			}
			body = append(appendLong(body, int64(len(key))), key...)
			if body, err = r.value(body, depth); err != nil {
				return nil, err
			}
			if r.take('}') {
				break
			}
			if err := r.expect(','); err != nil {
				return nil, err
			}
		}
	}
	return block(out, len(keys), body), nil
}

func (r *reader) field(expected string) error {
	name, err := r.string()
	if err != nil {
		return err
	}
	if name != expected {
		return refuse("invalid_datum")
	}
	return r.expect(':')
}

// string reads one JSON string. Raw control characters, invalid UTF-8 and
// unpaired surrogate escapes are refused.
func (r *reader) string() (string, error) {
	if c, ok := r.peek(); !ok || c != '"' {
		return "", refuse("invalid_datum")
	}
	r.pos++
	var out []byte
	for {
		if r.pos >= len(r.text) {
			return "", refuse("invalid_datum")
		}
		c := r.text[r.pos]
		switch {
		case c == '"':
			r.pos++
			if !utf8.Valid(out) {
				return "", refuse("invalid_datum")
			}
			return string(out), nil
		case c < 0x20:
			return "", refuse("invalid_datum")
		case c != '\\':
			out = append(out, c)
			r.pos++
			continue
		}
		if r.pos+1 >= len(r.text) {
			return "", refuse("invalid_datum")
		}
		escape := r.text[r.pos+1]
		r.pos += 2
		switch escape {
		case '"', '\\', '/':
			out = append(out, escape)
		case 'b':
			out = append(out, '\b')
		case 'f':
			out = append(out, '\f')
		case 'n':
			out = append(out, '\n')
		case 'r':
			out = append(out, '\r')
		case 't':
			out = append(out, '\t')
		case 'u':
			unit, ok := r.hex4()
			if !ok {
				return "", refuse("invalid_datum")
			}
			code := rune(unit)
			switch {
			case utf16.IsSurrogate(code) && code < 0xdc00:
				if r.pos+1 >= len(r.text) || r.text[r.pos] != '\\' || r.text[r.pos+1] != 'u' {
					return "", refuse("invalid_datum")
				}
				r.pos += 2
				low, ok := r.hex4()
				if !ok {
					return "", refuse("invalid_datum")
				}
				code = utf16.DecodeRune(code, rune(low))
				if code == utf8.RuneError {
					return "", refuse("invalid_datum")
				}
			case utf16.IsSurrogate(code):
				return "", refuse("invalid_datum")
			}
			out = utf8.AppendRune(out, code)
		default:
			return "", refuse("invalid_datum")
		}
	}
}

func (r *reader) hex4() (uint16, bool) {
	if r.pos+4 > len(r.text) {
		return 0, false
	}
	var unit uint16
	for _, c := range r.text[r.pos : r.pos+4] {
		var digit byte
		switch {
		case c >= '0' && c <= '9':
			digit = c - '0'
		case c >= 'a' && c <= 'f':
			digit = c - 'a' + 10
		case c >= 'A' && c <= 'F':
			digit = c - 'A' + 10
		default:
			return 0, false
		}
		unit = unit<<4 | uint16(digit)
	}
	r.pos += 4
	return unit, true
}

func (r *reader) number() []byte {
	r.skipWhitespace()
	start := r.pos
	for r.pos < len(r.text) {
		switch c := r.text[r.pos]; {
		case c >= '0' && c <= '9', c == '+', c == '-', c == '.', c == 'e', c == 'E':
			r.pos++
			continue
		}
		break
	}
	return r.text[start:r.pos]
}

func (r *reader) skipWhitespace() {
	for r.pos < len(r.text) {
		switch r.text[r.pos] {
		case ' ', '\t', '\n', '\r':
			r.pos++
			continue
		}
		return
	}
}

func (r *reader) peek() (byte, bool) {
	r.skipWhitespace()
	if r.pos >= len(r.text) {
		return 0, false
	}
	return r.text[r.pos], true
}

func (r *reader) literal(word string) bool {
	r.skipWhitespace()
	if len(r.text)-r.pos >= len(word) && string(r.text[r.pos:r.pos+len(word)]) == word {
		r.pos += len(word)
		return true
	}
	return false
}

func (r *reader) take(c byte) bool {
	if next, ok := r.peek(); ok && next == c {
		r.pos++
		return true
	}
	return false
}

func (r *reader) expect(c byte) error {
	if !r.take(c) {
		return refuse("invalid_datum")
	}
	return nil
}
