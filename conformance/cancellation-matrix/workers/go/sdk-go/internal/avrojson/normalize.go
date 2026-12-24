package avrojson

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
)

// marker is the codec text every Avro JSON envelope carries. An answer
// without it is returned unchanged without parsing.
var marker = []byte(Codec)

type span struct{ start, end int }

// Normalize replaces each {"codec":"avro-json","value":…} envelope in a
// Server answer with the binary envelope {"codec":"avro","blob":…}. Every
// other byte of the answer is kept, so binary envelopes and all other members
// reach the SDK exactly as the Server sent them. It reports how many
// envelopes it replaced.
//
// The Server projects each map's members in the stored frame's entry order,
// and Transcode writes the entries in the order the members arrive, so the
// blob is the stored frame byte for byte: the same blob a binary answer
// carries, whichever SDK wrote the map. An envelope that is not exactly codec
// and value, or whose datum is not one valid Value, is an error.
func Normalize(body []byte) ([]byte, int, error) {
	if !bytes.Contains(body, marker) {
		return body, 0, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	var envelopes []span
	if err := walk(decoder, &envelopes); err != nil {
		return nil, 0, err
	}
	if _, err := decoder.Token(); err != io.EOF {
		return nil, 0, errors.New("answer holds more than one JSON value")
	}
	if len(envelopes) == 0 {
		return body, 0, nil
	}
	out := make([]byte, 0, len(body))
	last := 0
	for _, envelope := range envelopes {
		blob, err := envelopeBlob(body[envelope.start:envelope.end])
		if err != nil {
			return nil, 0, err
		}
		out = append(out, body[last:envelope.start]...)
		out = append(out, `{"codec":"avro","blob":"`...)
		out = append(out, blob...)
		out = append(out, `"}`...)
		last = envelope.end
	}
	return append(out, body[last:]...), len(envelopes), nil
}

// walk reads one JSON value and records the byte span of every object whose
// codec member is "avro-json". Spans are kept in document order; an
// envelope nested inside another is dropped, since the outer one is replaced
// whole.
func walk(decoder *json.Decoder, envelopes *[]span) error {
	token, err := decoder.Token()
	if err != nil {
		return err
	}
	delim, ok := token.(json.Delim)
	if !ok {
		return nil
	}
	switch delim {
	case '[':
		for decoder.More() {
			if err := walk(decoder, envelopes); err != nil {
				return err
			}
		}
		_, err := decoder.Token()
		return err
	case '{':
		start := int(decoder.InputOffset()) - 1
		first := len(*envelopes)
		envelope := false
		for decoder.More() {
			key, err := decoder.Token()
			if err != nil {
				return err
			}
			if key == "codec" {
				value, err := decoder.Token()
				if err != nil {
					return err
				}
				if value == Codec {
					envelope = true
				}
				if _, ok := value.(json.Delim); ok {
					// A non-string codec member is skipped like any other value.
					if err := skip(decoder); err != nil {
						return err
					}
				}
				continue
			}
			if err := walk(decoder, envelopes); err != nil {
				return err
			}
		}
		if _, err := decoder.Token(); err != nil {
			return err
		}
		if envelope {
			*envelopes = append((*envelopes)[:first], span{start: start, end: int(decoder.InputOffset())})
		}
		return nil
	default:
		return fmt.Errorf("unexpected JSON delimiter %q", delim)
	}
}

// skip reads the rest of a composite value whose opening delimiter was read.
func skip(decoder *json.Decoder) error {
	for depth := 1; depth > 0; {
		token, err := decoder.Token()
		if err != nil {
			return err
		}
		if delim, ok := token.(json.Delim); ok {
			if delim == '[' || delim == '{' {
				depth++
			} else {
				depth--
			}
		}
	}
	return nil
}

// envelopeBlob converts one Avro JSON envelope to its base64 frame.
func envelopeBlob(raw []byte) (string, error) {
	var members map[string]json.RawMessage
	if err := json.Unmarshal(raw, &members); err != nil {
		return "", err
	}
	value, hasValue := members["value"]
	if len(members) != 2 || !hasValue || string(members["codec"]) != `"`+Codec+`"` || countMembers(raw) != 2 {
		return "", errors.New("Avro JSON payload must have exactly codec and value")
	}
	blob, err := Transcode(value, 0)
	if err != nil {
		return "", fmt.Errorf("Avro JSON payload is not a valid Value: %w", err)
	}
	return blob, nil
}

// countMembers counts the top-level members of one JSON object, so a
// repeated member is not hidden by the map decoding.
func countMembers(raw []byte) int {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if token, err := decoder.Token(); err != nil || token != json.Delim('{') {
		return -1
	}
	count := 0
	for decoder.More() {
		if _, err := decoder.Token(); err != nil {
			return -1
		}
		var value json.RawMessage
		if err := decoder.Decode(&value); err != nil {
			return -1
		}
		count++
	}
	return count
}
