// Package historyexport decodes, canonicalizes and verifies workflow history
// exports for the worker replayer and the client.
package historyexport

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"unicode/utf16"
	"unicode/utf8"
)

// Decode preserves JSON numbers and refuses duplicate members and
// invalid Unicode before the decoder can silently replace it.
func Decode(raw []byte) (any, error) {
	if !json.Valid(raw) || !utf8.Valid(raw) || !validHistoryEscapes(raw) {
		return nil, errors.New("history contains invalid JSON or Unicode")
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	return readHistoryJSONValue(d)
}

func validHistoryEscapes(raw []byte) bool {
	for start := 0; start < len(raw); start++ {
		if raw[start] != '\\' {
			continue
		}
		start++
		if raw[start] != 'u' {
			continue
		}
		unit, _ := strconv.ParseUint(string(raw[start+1:start+5]), 16, 16)
		start += 4
		if unit < 0xd800 || unit > 0xdfff {
			continue
		}
		if unit >= 0xdc00 || start+6 >= len(raw) || raw[start+1] != '\\' || raw[start+2] != 'u' {
			return false
		}
		low, _ := strconv.ParseUint(string(raw[start+3:start+7]), 16, 16)
		if low < 0xdc00 || low > 0xdfff {
			return false
		}
		start += 6
	}
	return true
}

func readHistoryJSONValue(d *json.Decoder) (any, error) {
	token, err := d.Token()
	if err != nil {
		return nil, err
	}
	switch token {
	case json.Delim('{'):
		object := make(map[string]any)
		for d.More() {
			key, err := d.Token()
			if err != nil {
				return nil, err
			}
			name := key.(string) // json.Valid already checked the object shape.
			if _, exists := object[name]; exists {
				return nil, errors.New("history contains a duplicate JSON member")
			}
			object[name], err = readHistoryJSONValue(d)
			if err != nil {
				return nil, err
			}
		}
		_, err = d.Token()
		return object, err
	case json.Delim('['):
		list := []any{}
		for d.More() {
			value, err := readHistoryJSONValue(d)
			if err != nil {
				return nil, err
			}
			list = append(list, value)
		}
		_, err = d.Token()
		return list, err
	default:
		if number, ok := token.(json.Number); ok {
			return canonicalHistoryNumber(number)
		}
		return token, nil
	}
}

// EncodeCanonical writes json-recursive-ksort-v1. The Go encoder
// sorts object keys. The history profile escapes non-ASCII strings as UTF-16.
func EncodeCanonical(value any) ([]byte, error) {
	var sorted bytes.Buffer
	encoder := json.NewEncoder(&sorted)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		return nil, err
	}
	var canonical strings.Builder
	for _, char := range strings.TrimSuffix(sorted.String(), "\n") {
		switch {
		case char < 128:
			canonical.WriteRune(char)
		case char <= 0xffff:
			fmt.Fprintf(&canonical, "\\u%04x", char)
		default:
			high, low := utf16.EncodeRune(char)
			fmt.Fprintf(&canonical, "\\u%04x\\u%04x", high, low)
		}
	}
	return []byte(canonical.String()), nil
}

func canonicalHistoryNumber(number json.Number) (json.Number, error) {
	if !strings.ContainsAny(number.String(), ".eE") {
		if number == "-0" {
			return "0", nil
		}
		return number, nil
	}
	value, err := number.Float64()
	if err != nil {
		return "", errors.New("history numbers must be finite")
	}
	scientific := strconv.FormatFloat(value, 'e', -1, 64)
	mantissa, exponent, _ := strings.Cut(scientific, "e")
	power, _ := strconv.Atoi(exponent)
	if -4 <= power && power < 17 {
		return json.Number(withHistoryFraction(strconv.FormatFloat(value, 'f', -1, 64))), nil
	}
	return json.Number(withHistoryFraction(mantissa) + fmt.Sprintf("e%+d", power)), nil
}

func withHistoryFraction(value string) string {
	if strings.Contains(value, ".") {
		return value
	}
	return value + ".0"
}
