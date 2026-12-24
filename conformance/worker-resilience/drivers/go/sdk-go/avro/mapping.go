package avro

import (
	"encoding"
	"encoding/json"
	"math"
	"reflect"
	"time"
	"unicode/utf8"
)

var (
	valueType           = reflect.TypeFor[Value]()
	timeType            = reflect.TypeFor[time.Time]()
	durationType        = reflect.TypeFor[time.Duration]()
	jsonMarshalerType   = reflect.TypeFor[json.Marshaler]()
	textMarshalerType   = reflect.TypeFor[encoding.TextMarshaler]()
	jsonUnmarshalerType = reflect.TypeFor[json.Unmarshaler]()
	textUnmarshalerType = reflect.TypeFor[encoding.TextUnmarshaler]()
	zeroTesterType      = reflect.TypeFor[zeroTester]()
)

type zeroTester interface{ IsZero() bool }

// Marshal maps a Go value to a Value and returns its single-object frame.
func Marshal(v any) ([]byte, error) {
	value, err := ValueOf(v)
	if err != nil {
		return nil, err
	}
	return EncodeValue(value)
}

// Unmarshal decodes a single-object frame into the Go value out points to.
// Map keys without a matching struct field are ignored.
func Unmarshal(frame []byte, out any) error {
	value, err := DecodeValue(frame)
	if err != nil {
		return err
	}
	return value.Decode(out)
}

// ValueOf maps a Go value to a Value. See the package documentation for the
// mapping. A Value, or a pointer to one, maps to itself.
func ValueOf(v any) (Value, error) {
	return valueOf(reflect.ValueOf(v), "", 0)
}

func valueOf(rv reflect.Value, path string, depth int) (Value, error) {
	if !rv.IsValid() {
		return Null(), nil
	}
	if depth > MaxDepth {
		return Value{}, newError(CodeUnsupportedValueType, path, "nesting exceeds %d levels", MaxDepth)
	}
	t := rv.Type()
	switch t {
	case valueType:
		return rv.Interface().(Value), nil
	case timeType:
		return timeValue(rv.Interface().(time.Time), path)
	case durationType:
		return Value{}, durationUnsupported(path)
	}
	if err := refuseCustomEncoding(t, path); err != nil {
		return Value{}, err
	}

	switch t.Kind() {
	case reflect.Bool:
		return Bool(rv.Bool()), nil
	case reflect.String:
		s := rv.String()
		if !utf8.ValidString(s) {
			return Value{}, newError(CodeInvalidUTF8String, path, "strings must be valid UTF-8; use []byte for binary data")
		}
		return String(s), nil
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		return Long(rv.Int()), nil
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		u := rv.Uint()
		if u > math.MaxInt64 {
			return Value{}, newError(CodeIntegerOverflow, path, "%d exceeds the signed 64-bit range of an Avro long", u)
		}
		return Long(int64(u)), nil
	case reflect.Float32, reflect.Float64:
		f := rv.Float()
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return Value{}, newError(CodeNonFiniteFloat, path, "Avro Value doubles must be finite")
		}
		return Double(f), nil
	case reflect.Slice:
		if rv.IsNil() {
			return Null(), nil
		}
		if t.Elem().Kind() == reflect.Uint8 {
			return Bytes(rv.Bytes()), nil
		}
		return arrayOf(rv, path, depth)
	case reflect.Array:
		return arrayOf(rv, path, depth)
	case reflect.Map:
		return mapOf(rv, path, depth)
	case reflect.Struct:
		return structOf(rv, path, depth)
	case reflect.Pointer, reflect.Interface:
		if rv.IsNil() {
			return Null(), nil
		}
		return valueOf(rv.Elem(), path, depth+1)
	default:
		return Value{}, newError(CodeUnsupportedValueType, path, "%s has no Avro Value mapping", t)
	}
}

func timeValue(t time.Time, path string) (Value, error) {
	if _, offset := t.Zone(); offset%60 != 0 {
		return Value{}, newError(CodeUnsupportedValueType, path,
			"RFC 3339 cannot preserve time.Time offsets with a seconds component; convert to UTC explicitly")
	}
	text, err := t.MarshalText()
	if err != nil {
		return Value{}, newError(CodeUnsupportedValueType, path, "time.Time is not representable in RFC 3339: %v", err)
	}
	return String(string(text)), nil
}

func durationUnsupported(path string) *Error {
	return newError(CodeUnsupportedValueType, path,
		"time.Duration requires explicit conversion to a portable payload type")
}

// refuseCustomEncoding refuses types whose JSON or text marshaling would make
// encoding/json produce something other than the field-by-field mapping.
func refuseCustomEncoding(t reflect.Type, path string) *Error {
	if t.Kind() == reflect.Interface || t.Kind() == reflect.Pointer {
		return nil
	}
	pt := reflect.PointerTo(t)
	for _, m := range []reflect.Type{jsonMarshalerType, textMarshalerType, jsonUnmarshalerType, textUnmarshalerType} {
		if t.Implements(m) || pt.Implements(m) {
			return newError(CodeUnsupportedValueType, path,
				"%s implements %s; convert it to a supported value explicitly", t, m)
		}
	}
	return nil
}

func arrayOf(rv reflect.Value, path string, depth int) (Value, error) {
	items := make([]Value, rv.Len())
	for i := range items {
		item, err := valueOf(rv.Index(i), indexPath(path, i), depth+1)
		if err != nil {
			return Value{}, err
		}
		items[i] = item
	}
	return Value{kind: KindArray, items: items}, nil
}

func mapOf(rv reflect.Value, path string, depth int) (Value, error) {
	if rv.Type().Key().Kind() != reflect.String {
		return Value{}, newError(CodeInvalidMapKey, path,
			"Avro Value maps require string keys, not %s; keys are never stringified", rv.Type().Key())
	}
	if rv.IsNil() {
		return Null(), nil
	}
	entries := make([]Entry, 0, rv.Len())
	iter := rv.MapRange()
	for iter.Next() {
		key := iter.Key().String()
		keyPath := keyPath(path, key)
		if !utf8.ValidString(key) {
			return Value{}, newError(CodeInvalidUTF8String, keyPath, "map keys must be valid UTF-8")
		}
		item, err := valueOf(iter.Value(), keyPath, depth+1)
		if err != nil {
			return Value{}, err
		}
		entries = append(entries, Entry{Key: key, Value: item})
	}
	return mapFromEntries(entries), nil
}

func structOf(rv reflect.Value, path string, depth int) (Value, error) {
	info := cachedStructInfo(rv.Type())
	if info.err != nil {
		return Value{}, &Error{Code: info.err.Code, Path: path, Message: info.err.Message}
	}
	entries := make([]Entry, 0, len(info.fields))
	for _, f := range info.fields {
		fv, ok := fieldByIndex(rv, f.index)
		if !ok {
			continue // promoted through a nil embedded pointer
		}
		if f.omitEmpty && isEmpty(fv) || f.omitZero && isZero(fv) {
			continue
		}
		item, err := valueOf(fv, keyPath(path, f.name), depth+1)
		if err != nil {
			return Value{}, err
		}
		entries = append(entries, Entry{Key: f.name, Value: item})
	}
	return mapFromEntries(entries), nil
}

// fieldByIndex follows index without allocating; it reports false when an
// embedded pointer on the way is nil.
func fieldByIndex(rv reflect.Value, index []int) (reflect.Value, bool) {
	for i, x := range index {
		if i > 0 && rv.Kind() == reflect.Pointer {
			if rv.IsNil() {
				return reflect.Value{}, false
			}
			rv = rv.Elem()
		}
		rv = rv.Field(x)
	}
	return rv, true
}

// isZero honors the field type's IsZero method for json:",omitzero".
func isZero(v reflect.Value) bool {
	if !v.CanInterface() {
		return v.IsZero()
	}
	t := v.Type()
	if t.Implements(zeroTesterType) {
		switch v.Kind() {
		case reflect.Interface:
			if v.IsNil() || (v.Elem().Kind() == reflect.Pointer && v.Elem().IsNil()) {
				return true
			}
		case reflect.Pointer:
			if v.IsNil() {
				return true
			}
		}
		return v.Interface().(zeroTester).IsZero()
	}
	if reflect.PointerTo(t).Implements(zeroTesterType) {
		if !v.CanAddr() {
			// A non-addressable struct value still uses pointer-receiver IsZero.
			copy := reflect.New(t).Elem()
			copy.Set(v)
			v = copy
		}
		return v.Addr().Interface().(zeroTester).IsZero()
	}
	return v.IsZero()
}

// isEmpty matches encoding/json's omitempty test.
func isEmpty(v reflect.Value) bool {
	switch v.Kind() {
	case reflect.Array, reflect.Map, reflect.Slice, reflect.String:
		return v.Len() == 0
	case reflect.Bool, reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64,
		reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64, reflect.Uintptr,
		reflect.Float32, reflect.Float64, reflect.Interface, reflect.Pointer:
		return v.IsZero()
	default:
		return false
	}
}
