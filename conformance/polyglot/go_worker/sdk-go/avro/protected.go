package avro

import "bytes"

// ProtectionAlgorithm is the algorithm identifier in ProtectedValue v1.
const ProtectionAlgorithm = "xchacha20poly1305-ietf"

// ProtectedValue carries the key identity, nonce, and authenticated ciphertext
// in the v1 ProtectedValue single-object schema.
type ProtectedValue struct {
	KeyID      string
	Nonce      []byte
	Ciphertext []byte
}

// IsProtectedValue reports whether the frame uses the ProtectedValue schema.
func IsProtectedValue(frame []byte) bool {
	return len(frame) >= frameHeaderLen && bytes.Equal(frame[:2], singleObjectMagic[:]) &&
		bytes.Equal(frame[2:frameHeaderLen], protectedValueFingerprint[:])
}

// ValidProtectionKeyID reports whether id matches the v1 key identity syntax.
func ValidProtectionKeyID(id string) bool {
	if len(id) == 0 || len(id) > 128 {
		return false
	}
	for i := range len(id) {
		c := id[i]
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') {
			continue
		}
		switch c {
		case '.', '_', ':', '-':
		default:
			return false
		}
	}
	return true
}

// EncodeProtectedValue frames ciphertext using the v1 schema.
func EncodeProtectedValue(value ProtectedValue) ([]byte, error) {
	if !ValidProtectionKeyID(value.KeyID) || len(value.Nonce) != 24 || len(value.Ciphertext) < 16 {
		return nil, invalidProtectedValue()
	}
	frame := append([]byte{}, singleObjectMagic[:]...)
	frame = append(frame, protectedValueFingerprint[:]...)
	frame = appendLong(frame, 1)
	for _, field := range [][]byte{[]byte(ProtectionAlgorithm), []byte(value.KeyID), value.Nonce, value.Ciphertext} {
		frame = appendLong(frame, int64(len(field)))
		frame = append(frame, field...)
	}
	return frame, nil
}

// DecodeProtectedValue validates the structure before any key lookup. The
// returned nonce and ciphertext refer to frame.
func DecodeProtectedValue(frame []byte) (ProtectedValue, error) {
	if !IsProtectedValue(frame) {
		return ProtectedValue{}, invalidProtectedValue()
	}
	d := decoder{data: frame[frameHeaderLen:]}
	version, err := d.long()
	if err != nil || version != 1 {
		return ProtectedValue{}, invalidProtectedValue()
	}
	algorithm, err := readProtectedField(&d)
	if err != nil || string(algorithm) != ProtectionAlgorithm {
		return ProtectedValue{}, invalidProtectedValue()
	}
	key, err := readProtectedField(&d)
	if err != nil || len(key) > 128 || !ValidProtectionKeyID(string(key)) {
		return ProtectedValue{}, invalidProtectedValue()
	}
	nonce, err := readProtectedField(&d)
	if err != nil || len(nonce) != 24 {
		return ProtectedValue{}, invalidProtectedValue()
	}
	ciphertext, err := readProtectedField(&d)
	if err != nil || len(ciphertext) < 16 || d.remaining() != 0 {
		return ProtectedValue{}, invalidProtectedValue()
	}
	return ProtectedValue{KeyID: string(key), Nonce: nonce, Ciphertext: ciphertext}, nil
}

func readProtectedField(d *decoder) ([]byte, error) {
	length, err := d.length()
	if err != nil {
		return nil, err
	}
	field := d.data[d.pos : d.pos+length]
	d.pos += length
	return field, nil
}

func invalidProtectedValue() error {
	return newError(CodePayloadEnvelopeUnsupported, "", "invalid protected Value v1 frame")
}
