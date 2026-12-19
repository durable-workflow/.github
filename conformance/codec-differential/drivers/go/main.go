// Command decode runs the Go SDK's Avro Value decoder over a corpus of
// payload blobs and prints each outcome in the differential harness format.
package main

import (
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"strconv"

	"go.durable-workflow.com/sdk/avro"
)

type corpus struct {
	Cases []struct {
		ID   string `json:"id"`
		Blob string `json:"blob"`
	} `json:"cases"`
}

type result struct {
	ID       string `json:"id"`
	Accepted bool   `json:"accepted"`
	Value    any    `json:"value,omitempty"`
	Code     string `json:"code,omitempty"`
	Message  string `json:"message,omitempty"`
}

func canonical(v avro.Value) any {
	switch v.Kind() {
	case avro.KindNull:
		return map[string]any{"null": nil}
	case avro.KindBoolean:
		b, _ := v.AsBool()
		return map[string]any{"boolean": b}
	case avro.KindLong:
		n, _ := v.AsLong()
		return map[string]any{"long": strconv.FormatInt(n, 10)}
	case avro.KindDouble:
		f, _ := v.AsDouble()
		return map[string]any{"double": fmt.Sprintf("%016x", math.Float64bits(f))}
	case avro.KindBytes:
		b, _ := v.AsBytes()
		return map[string]any{"bytes": hex.EncodeToString(b)}
	case avro.KindString:
		s, _ := v.AsString()
		return map[string]any{"string": s}
	case avro.KindArray:
		items, _ := v.Items()
		out := make([]any, 0, len(items))
		for _, item := range items {
			out = append(out, canonical(item))
		}
		return map[string]any{"array": out}
	case avro.KindMap:
		entries, _ := v.Entries()
		out := make([]any, 0, len(entries))
		for _, entry := range entries {
			out = append(out, []any{entry.Key, canonical(entry.Value)})
		}
		return map[string]any{"map": out}
	}
	panic(fmt.Sprintf("unknown Avro Value kind %v", v.Kind()))
}

func main() {
	if len(os.Args) != 1 {
		fmt.Fprintln(os.Stderr, "usage: decode < CORPUS.json")
		os.Exit(2)
	}
	data, err := io.ReadAll(os.Stdin)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	var input corpus
	if err := json.Unmarshal(data, &input); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	results := make([]result, 0, len(input.Cases))
	for _, c := range input.Cases {
		value, err := avro.DecodeBlob(c.Blob)
		if err == nil {
			results = append(results, result{ID: c.ID, Accepted: true, Value: canonical(value)})
			continue
		}
		code := "untyped_error"
		var typed *avro.Error
		if errors.As(err, &typed) {
			code = string(typed.Code)
		}
		results = append(results, result{ID: c.ID, Code: code, Message: err.Error()})
	}
	out, err := json.Marshal(map[string]any{"sdk": "go", "results": results})
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(2)
	}
	os.Stdout.Write(append(out, '\n'))
}
