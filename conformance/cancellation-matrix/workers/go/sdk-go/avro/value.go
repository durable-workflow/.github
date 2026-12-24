package avro

import (
	"math"
	"slices"
	"strings"
)

// Kind identifies which of the eight Value schema branches a Value holds.
type Kind uint8

// The Value kinds, in schema branch order.
const (
	KindNull Kind = iota
	KindBoolean
	KindLong
	KindDouble
	KindBytes
	KindString
	KindArray
	KindMap
)

var kindNames = [...]string{"null", "boolean", "long", "double", "bytes", "string", "array", "map"}

func (k Kind) String() string {
	if int(k) < len(kindNames) {
		return kindNames[k]
	}
	return "invalid"
}

// Entry is one key and value of a map Value.
type Entry struct {
	Key   string
	Value Value
}

// Value is one datum of the Value schema. The zero Value is null.
//
// A Value is immutable once built: constructors copy the slices they are
// given, and accessors return copies. Map entries are always held in sorted
// key order, which is also their wire order.
type Value struct {
	kind    Kind
	boolean bool
	long    int64
	double  float64
	text    string // string branch, and bytes branch stored as raw bytes
	items   []Value
	entries []Entry
}

// Null returns the null Value.
func Null() Value { return Value{} }

// Bool returns a boolean Value.
func Bool(b bool) Value { return Value{kind: KindBoolean, boolean: b} }

// Long returns a long Value.
func Long(i int64) Value { return Value{kind: KindLong, long: i} }

// Double returns a double Value. NaN and infinities are refused when the
// Value is encoded.
func Double(f float64) Value { return Value{kind: KindDouble, double: f} }

// Bytes returns a bytes Value holding a copy of b. A nil b is the empty
// byte string.
func Bytes(b []byte) Value { return Value{kind: KindBytes, text: string(b)} }

// String returns a string Value. Invalid UTF-8 is refused when the Value is
// encoded.
func String(s string) Value { return Value{kind: KindString, text: s} }

// Array returns an array Value holding a copy of items.
func Array(items ...Value) Value {
	return Value{kind: KindArray, items: slices.Clone(items)}
}

// Map returns a map Value holding a copy of entries in sorted key order.
func Map(entries map[string]Value) Value {
	sorted := make([]Entry, 0, len(entries))
	for k, v := range entries {
		sorted = append(sorted, Entry{Key: k, Value: v})
	}
	sortEntries(sorted)
	return Value{kind: KindMap, entries: sorted}
}

// mapFromEntries builds a map Value from entries with unique keys, taking
// ownership of the slice.
func mapFromEntries(entries []Entry) Value {
	sortEntries(entries)
	return Value{kind: KindMap, entries: entries}
}

func sortEntries(entries []Entry) {
	slices.SortFunc(entries, func(a, b Entry) int { return strings.Compare(a.Key, b.Key) })
}

// Kind reports which schema branch v holds.
func (v Value) Kind() Kind { return v.kind }

// IsNull reports whether v is null.
func (v Value) IsNull() bool { return v.kind == KindNull }

// AsBool returns the boolean held by v.
func (v Value) AsBool() (bool, bool) { return v.boolean, v.kind == KindBoolean }

// AsLong returns the long held by v.
func (v Value) AsLong() (int64, bool) { return v.long, v.kind == KindLong }

// AsDouble returns the double held by v.
func (v Value) AsDouble() (float64, bool) { return v.double, v.kind == KindDouble }

// AsBytes returns a copy of the bytes held by v. An empty byte string is a
// non-nil empty slice.
func (v Value) AsBytes() ([]byte, bool) {
	if v.kind != KindBytes {
		return nil, false
	}
	return []byte(v.text), true
}

// AsString returns the string held by v.
func (v Value) AsString() (string, bool) {
	if v.kind != KindString {
		return "", false
	}
	return v.text, true
}

// Items returns a copy of the items of an array Value.
func (v Value) Items() ([]Value, bool) {
	if v.kind != KindArray {
		return nil, false
	}
	return slices.Clone(v.items), true
}

// Entries returns a copy of the entries of a map Value, in sorted key order.
func (v Value) Entries() ([]Entry, bool) {
	if v.kind != KindMap {
		return nil, false
	}
	return slices.Clone(v.entries), true
}

// Lookup returns the value stored under key in a map Value.
func (v Value) Lookup(key string) (Value, bool) {
	if v.kind != KindMap {
		return Value{}, false
	}
	i, found := slices.BinarySearchFunc(v.entries, key, func(e Entry, k string) int {
		return strings.Compare(e.Key, k)
	})
	if !found {
		return Value{}, false
	}
	return v.entries[i].Value, true
}

// Len returns the number of items of an array or entries of a map, and zero
// for every other kind.
func (v Value) Len() int {
	switch v.kind {
	case KindArray:
		return len(v.items)
	case KindMap:
		return len(v.entries)
	default:
		return 0
	}
}

// Equal reports whether v and w hold the same branch and the same datum.
// Doubles compare by bit pattern, so negative zero differs from zero.
func (v Value) Equal(w Value) bool {
	if v.kind != w.kind {
		return false
	}
	switch v.kind {
	case KindNull:
		return true
	case KindBoolean:
		return v.boolean == w.boolean
	case KindLong:
		return v.long == w.long
	case KindDouble:
		return math.Float64bits(v.double) == math.Float64bits(w.double)
	case KindBytes, KindString:
		return v.text == w.text
	case KindArray:
		return slices.EqualFunc(v.items, w.items, Value.Equal)
	case KindMap:
		return slices.EqualFunc(v.entries, w.entries, func(a, b Entry) bool {
			return a.Key == b.Key && a.Value.Equal(b.Value)
		})
	default:
		return false
	}
}
