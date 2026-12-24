package avro

import (
	"math"
	"reflect"
	"time"
)

// Decode stores v in the Go value out points to. Map keys without a matching
// struct field are ignored.
//
// Decoding follows the package mapping in reverse. A long decodes into any
// integer type it fits, and into a float type when the conversion is exact.
// Null decodes into pointers, slices, maps and interfaces as nil, and is
// refused for every other type. Arrays decode into Go arrays of the same
// length only. Struct fields match map keys exactly.
func (v Value) Decode(out any) error {
	return decodeTop(v, out, false)
}

// DecodeStrict is like Decode, but a map key with no matching struct field is
// an error with CodeUnknownField.
func (v Value) DecodeStrict(out any) error {
	return decodeTop(v, out, true)
}

func decodeTop(v Value, out any, strict bool) error {
	rv := reflect.ValueOf(out)
	if !rv.IsValid() || rv.Kind() != reflect.Pointer || rv.IsNil() {
		return newError(CodeUnsupportedValueType, "", "Decode requires a non-nil pointer, not %T", out)
	}
	d := valueDecoder{strict: strict}
	return d.decode(v, rv.Elem(), "")
}

// Interface returns v as plain Go values: nil, bool, int64, float64, string,
// []byte, []any or map[string]any.
func (v Value) Interface() any {
	switch v.kind {
	case KindBoolean:
		return v.boolean
	case KindLong:
		return v.long
	case KindDouble:
		return v.double
	case KindBytes:
		return []byte(v.text)
	case KindString:
		return v.text
	case KindArray:
		items := make([]any, len(v.items))
		for i, item := range v.items {
			items[i] = item.Interface()
		}
		return items
	case KindMap:
		entries := make(map[string]any, len(v.entries))
		for _, e := range v.entries {
			entries[e.Key] = e.Value.Interface()
		}
		return entries
	default:
		return nil
	}
}

type valueDecoder struct {
	strict bool
}

func mismatch(v Value, t reflect.Type, path string) *Error {
	return newError(CodeUnsupportedValueType, path, "cannot decode Avro %s into %s", v.kind, t)
}

func (d valueDecoder) decode(v Value, rv reflect.Value, path string) error {
	t := rv.Type()
	switch t {
	case valueType:
		rv.Set(reflect.ValueOf(v))
		return nil
	case timeType:
		return decodeTime(v, rv, path)
	case durationType:
		return durationUnsupported(path)
	}
	if err := refuseCustomEncoding(t, path); err != nil {
		return err
	}

	switch t.Kind() {
	case reflect.Interface:
		return decodeInterface(v, rv, t, path)
	case reflect.Pointer:
		if v.kind == KindNull {
			rv.SetZero()
			return nil
		}
		if rv.IsNil() {
			rv.Set(reflect.New(t.Elem()))
		}
		return d.decode(v, rv.Elem(), path)
	case reflect.Bool:
		if v.kind != KindBoolean {
			return mismatch(v, t, path)
		}
		rv.SetBool(v.boolean)
		return nil
	case reflect.String:
		if v.kind != KindString {
			return mismatch(v, t, path)
		}
		rv.SetString(v.text)
		return nil
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		if v.kind != KindLong {
			return mismatch(v, t, path)
		}
		if rv.OverflowInt(v.long) {
			return newError(CodeIntegerOverflow, path, "%d does not fit %s", v.long, t)
		}
		rv.SetInt(v.long)
		return nil
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		if v.kind != KindLong {
			return mismatch(v, t, path)
		}
		if v.long < 0 || rv.OverflowUint(uint64(v.long)) {
			return newError(CodeIntegerOverflow, path, "%d does not fit %s", v.long, t)
		}
		rv.SetUint(uint64(v.long))
		return nil
	case reflect.Float32, reflect.Float64:
		return decodeFloat(v, rv, t, path)
	case reflect.Slice:
		return d.decodeSlice(v, rv, t, path)
	case reflect.Array:
		if v.kind != KindArray || len(v.items) != rv.Len() {
			if v.kind == KindArray {
				return newError(CodeUnsupportedValueType, path, "cannot decode %d items into %s", len(v.items), t)
			}
			return mismatch(v, t, path)
		}
		for i, item := range v.items {
			if err := d.decode(item, rv.Index(i), indexPath(path, i)); err != nil {
				return err
			}
		}
		return nil
	case reflect.Map:
		return d.decodeMap(v, rv, t, path)
	case reflect.Struct:
		return d.decodeStruct(v, rv, t, path)
	default:
		return newError(CodeUnsupportedValueType, path, "%s has no Avro Value mapping", t)
	}
}

func decodeTime(v Value, rv reflect.Value, path string) error {
	if v.kind != KindString {
		return mismatch(v, rv.Type(), path)
	}
	parsed, err := time.Parse(time.RFC3339Nano, v.text)
	if err != nil {
		return newError(CodeUnsupportedValueType, path, "time.Time requires an RFC 3339 string with an offset: %v", err)
	}
	rv.Set(reflect.ValueOf(parsed))
	return nil
}

func decodeInterface(v Value, rv reflect.Value, t reflect.Type, path string) error {
	if v.kind == KindNull {
		rv.SetZero()
		return nil
	}
	if t.NumMethod() != 0 {
		return mismatch(v, t, path)
	}
	rv.Set(reflect.ValueOf(v.Interface()))
	return nil
}

func decodeFloat(v Value, rv reflect.Value, t reflect.Type, path string) error {
	var f float64
	switch v.kind {
	case KindDouble:
		f = v.double
	case KindLong:
		f = float64(v.long)
		// Accept a long only when the float holds it exactly.
		if f >= math.MaxInt64 || int64(f) != v.long {
			return newError(CodeUnsupportedValueType, path, "long %d is not exactly representable as %s", v.long, t)
		}
		if t.Kind() == reflect.Float32 && float64(float32(f)) != f {
			return newError(CodeUnsupportedValueType, path, "long %d is not exactly representable as %s", v.long, t)
		}
	default:
		return mismatch(v, t, path)
	}
	if rv.OverflowFloat(f) {
		return newError(CodeUnsupportedValueType, path, "%g does not fit %s", f, t)
	}
	rv.SetFloat(f)
	return nil
}

func (d valueDecoder) decodeSlice(v Value, rv reflect.Value, t reflect.Type, path string) error {
	if v.kind == KindNull {
		rv.SetZero()
		return nil
	}
	if t.Elem().Kind() == reflect.Uint8 {
		if v.kind != KindBytes {
			return mismatch(v, t, path)
		}
		rv.SetBytes([]byte(v.text))
		return nil
	}
	switch v.kind {
	case KindArray:
		slice := reflect.MakeSlice(t, len(v.items), len(v.items))
		for i, item := range v.items {
			if err := d.decode(item, slice.Index(i), indexPath(path, i)); err != nil {
				return err
			}
		}
		rv.Set(slice)
		return nil
	default:
		return mismatch(v, t, path)
	}
}

func (d valueDecoder) decodeMap(v Value, rv reflect.Value, t reflect.Type, path string) error {
	if t.Key().Kind() != reflect.String {
		return newError(CodeInvalidMapKey, path, "Avro Value maps decode only into string-keyed maps, not %s", t)
	}
	switch v.kind {
	case KindNull:
		rv.SetZero()
		return nil
	case KindMap:
	default:
		return mismatch(v, t, path)
	}
	if rv.IsNil() {
		rv.Set(reflect.MakeMapWithSize(t, len(v.entries)))
	}
	for _, e := range v.entries {
		elem := reflect.New(t.Elem()).Elem()
		if err := d.decode(e.Value, elem, keyPath(path, e.Key)); err != nil {
			return err
		}
		rv.SetMapIndex(reflect.ValueOf(e.Key).Convert(t.Key()), elem)
	}
	return nil
}

func (d valueDecoder) decodeStruct(v Value, rv reflect.Value, t reflect.Type, path string) error {
	if v.kind != KindMap {
		return mismatch(v, t, path)
	}
	info := cachedStructInfo(t)
	if info.err != nil {
		return &Error{Code: info.err.Code, Path: path, Message: info.err.Message}
	}
	for _, e := range v.entries {
		entryPath := keyPath(path, e.Key)
		i, ok := info.byName[e.Key]
		if !ok {
			if d.strict {
				return newError(CodeUnknownField, entryPath, "%s has no field for key %q", t, e.Key)
			}
			continue
		}
		field, err := settableField(rv, info.fields[i].index, entryPath)
		if err != nil {
			return err
		}
		if err := d.decode(e.Value, field, entryPath); err != nil {
			return err
		}
	}
	return nil
}

// settableField follows index, allocating nil embedded pointers on the way.
func settableField(rv reflect.Value, index []int, path string) (reflect.Value, error) {
	for i, x := range index {
		if i > 0 && rv.Kind() == reflect.Pointer {
			if rv.IsNil() {
				if !rv.CanSet() {
					return reflect.Value{}, newError(CodeUnsupportedValueType, path,
						"cannot allocate embedded pointer to unexported struct %s", rv.Type().Elem())
				}
				rv.Set(reflect.New(rv.Type().Elem()))
			}
			rv = rv.Elem()
		}
		rv = rv.Field(x)
	}
	return rv, nil
}
