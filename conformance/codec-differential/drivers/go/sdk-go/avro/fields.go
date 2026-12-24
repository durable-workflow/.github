package avro

import (
	"reflect"
	"slices"
	"strings"
	"sync"
	"unicode"
)

// structField is one map key of a struct, chosen by the same rules as
// encoding/json: the `json` tag name, or the Go field name; "-" skips the
// field; fields of untagged embedded structs are promoted; among fields with
// the same name the shallowest wins, then a tagged one, and otherwise all of
// them are dropped.
type structField struct {
	name      string
	index     []int
	typ       reflect.Type
	tagged    bool
	omitEmpty bool
	omitZero  bool
}

type structInfo struct {
	fields []structField
	byName map[string]int
	err    *Error
}

var structCache sync.Map // reflect.Type -> *structInfo

func cachedStructInfo(t reflect.Type) *structInfo {
	if info, ok := structCache.Load(t); ok {
		return info.(*structInfo)
	}
	info := buildStructInfo(t)
	actual, _ := structCache.LoadOrStore(t, info)
	return actual.(*structInfo)
}

func buildStructInfo(t reflect.Type) *structInfo {
	type queued struct {
		typ   reflect.Type
		index []int
	}
	var candidates []structField
	var current []queued
	next := []queued{{typ: t}}
	nextCount := map[reflect.Type]int{t: 1}
	visited := map[reflect.Type]bool{}

	for len(next) > 0 {
		current, next = next, nil
		count := nextCount
		nextCount = make(map[reflect.Type]int)
		for _, q := range current {
			if visited[q.typ] {
				continue
			}
			visited[q.typ] = true
			for i := range q.typ.NumField() {
				sf := q.typ.Field(i)
				ft := sf.Type
				if sf.Anonymous {
					if ft.Kind() == reflect.Pointer {
						ft = ft.Elem()
					}
					if !sf.IsExported() && ft.Kind() != reflect.Struct {
						continue
					}
				} else if !sf.IsExported() {
					continue
				}
				tag := sf.Tag.Get("json")
				if tag == "-" {
					continue
				}
				name, opts, _ := strings.Cut(tag, ",")
				if !validTagName(name) {
					name = ""
				}
				index := append(slices.Clone(q.index), i)
				if name == "" && sf.Anonymous && ft.Kind() == reflect.Struct {
					nextCount[ft]++
					if nextCount[ft] == 1 {
						next = append(next, queued{typ: ft, index: index})
					}
					continue
				}
				options := strings.Split(opts, ",")
				if slices.Contains(options, "string") {
					return &structInfo{err: newError(CodeUnsupportedValueType, "",
						"%s.%s: the `json:\",string\"` option is not supported; it would change the value's Avro type",
						t, sf.Name)}
				}
				field := structField{
					name:      name,
					index:     index,
					typ:       sf.Type,
					tagged:    name != "",
					omitEmpty: slices.Contains(options, "omitempty"),
					omitZero:  slices.Contains(options, "omitzero"),
				}
				if field.name == "" {
					field.name = sf.Name
				}
				candidates = append(candidates, field)
				// Two paths to the same type at this depth make its fields
				// ambiguous unless a shallower field wins.
				if count[q.typ] > 1 {
					candidates = append(candidates, field)
				}
			}
		}
	}

	info := &structInfo{byName: map[string]int{}}
	slices.SortStableFunc(candidates, func(a, b structField) int {
		if c := strings.Compare(a.name, b.name); c != 0 {
			return c
		}
		return len(a.index) - len(b.index)
	})
	for i := 0; i < len(candidates); {
		j := i + 1
		for j < len(candidates) && candidates[j].name == candidates[i].name {
			j++
		}
		if dominant, ok := dominantField(candidates[i:j]); ok {
			info.fields = append(info.fields, dominant)
		}
		i = j
	}
	// Encode in Go declaration order like encoding/json; the map encoder
	// sorts keys for the wire anyway.
	slices.SortFunc(info.fields, func(a, b structField) int { return slices.Compare(a.index, b.index) })
	for i, f := range info.fields {
		info.byName[f.name] = i
	}
	return info
}

// dominantField picks the field that wins among fields sharing one name,
// which are sorted by depth.
func dominantField(fields []structField) (structField, bool) {
	depth := len(fields[0].index)
	var winner *structField
	for i := range fields {
		f := &fields[i]
		if len(f.index) > depth {
			break
		}
		if !f.tagged {
			continue
		}
		if winner != nil {
			return structField{}, false
		}
		winner = f
	}
	if winner != nil {
		return *winner, true
	}
	if len(fields) > 1 && len(fields[1].index) == depth {
		return structField{}, false
	}
	return fields[0], true
}

func validTagName(name string) bool {
	if name == "" {
		return false
	}
	for _, c := range name {
		switch {
		case strings.ContainsRune("!#$%&()*+-./:;<=>?@[]^_{|}~ ", c):
		case !unicode.IsLetter(c) && !unicode.IsDigit(c):
			return false
		}
	}
	return true
}
