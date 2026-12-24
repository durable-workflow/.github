// Package payload binds Avro Value frames to their workflow protocol context.
package payload

import (
	"encoding/base64"
	"encoding/binary"
	"errors"
	"math"
	"unicode/utf8"

	"go.durable-workflow.com/sdk/avro"
)

// Boundary identifies a logical payload independently of its storage location.
type Boundary string

const (
	WorkflowInput    Boundary = "workflow_input"
	WorkflowResult   Boundary = "workflow_result"
	ActivityInput    Boundary = "activity_input"
	ActivityResult   Boundary = "activity_result"
	SignalInput      Boundary = "signal_input"
	UpdateInput      Boundary = "update_input"
	UpdateResult     Boundary = "update_result"
	QueryInput       Boundary = "query_input"
	QueryResult      Boundary = "query_result"
	SideEffectResult Boundary = "side_effect_result"
)

// Context binds a payload to the exact namespace and boundary of its protocol
// operation. Callers obtain the namespace from that operation.
type Context struct {
	Namespace string
	Boundary  Boundary
}

var (
	ErrInvalidContext       = errors.New("payload protection requires an authoritative namespace and boundary")
	ErrProtectionRequired   = errors.New("payload_protection_required")
	ErrKeyUnavailable       = errors.New("payload_key_unavailable")
	ErrAuthenticationFailed = errors.New("payload_authentication_failed")
	ErrPlaintextInvalid     = errors.New("payload_plaintext_invalid")
	ErrProtectionFailed     = errors.New("payload_protection_failed")
)

// AssociatedData returns the v1 authenticated bytes for keyID.
func (ctx Context) AssociatedData(keyID string) ([]byte, error) {
	if !ctx.valid() || !avro.ValidProtectionKeyID(keyID) {
		return nil, ErrInvalidContext
	}
	data := []byte("durable-workflow.payload-protection\x00\x01")
	for _, field := range []string{avro.ProtectionAlgorithm, keyID, ctx.Namespace, string(ctx.Boundary)} {
		data = binary.BigEndian.AppendUint32(data, uint32(len(field)))
		data = append(data, field...)
	}
	return data, nil
}

func (ctx Context) valid() bool {
	if ctx.Namespace == "" || uint64(len(ctx.Namespace)) > math.MaxUint32 || !utf8.ValidString(ctx.Namespace) {
		return false
	}
	switch ctx.Boundary {
	case WorkflowInput, WorkflowResult, ActivityInput, ActivityResult, SignalInput, UpdateInput,
		UpdateResult, QueryInput, QueryResult, SideEffectResult:
		return true
	default:
		return false
	}
}

// Protector seals and opens complete Avro Value frames with v1
// XChaCha20-Poly1305 and the associated data supplied by Context. Seal uses a
// fresh nonce; Open selects the named key and may return ErrKeyUnavailable.
//
// Protector won't gain methods in a v1 release. A later capability, such as
// key rotation reporting, will be a separate optional interface that a
// Protector can also implement. The SDK detects it with a type assertion,
// so existing implementations keep compiling.
type Protector interface {
	Seal(Context, []byte) (avro.ProtectedValue, error)
	Open(Context, avro.ProtectedValue) ([]byte, error)
}

// Codec encodes and decodes one logical Avro payload. Its zero value uses
// ordinary Value frames. AllowPlainRead enables migration reads when a
// Protector is set. Writes with a Protector always produce protected frames.
//
// DecodeOptions bounds every frame the codec decodes, plain or opened, and
// the clients and workers that hold the codec apply it to every payload they
// decode. Its zero value applies the avro package defaults.
type Codec struct {
	Protector      Protector
	AllowPlainRead bool
	DecodeOptions  avro.DecodeOptions
}

// Encode encodes a new value at its admission or commit boundary.
func (codec Codec) Encode(ctx Context, value avro.Value) (string, error) {
	frame, err := avro.EncodeValue(value)
	if err != nil {
		return "", err
	}
	return codec.seal(ctx, frame)
}

// Commit encodes an already prepared plain frame at its durable commit
// boundary. A retry of the committed operation should reuse the returned blob.
func (codec Codec) Commit(ctx Context, blob string) (string, error) {
	if codec.Protector == nil {
		return blob, nil
	}
	frame, err := base64.StdEncoding.Strict().DecodeString(blob)
	if err != nil || base64.StdEncoding.EncodeToString(frame) != blob {
		return "", ErrPlaintextInvalid
	}
	if _, err = codec.DecodeOptions.DecodeValue(frame); err != nil {
		return "", ErrPlaintextInvalid
	}
	return codec.seal(ctx, frame)
}

func (codec Codec) seal(ctx Context, frame []byte) (string, error) {
	if codec.Protector != nil {
		if !ctx.valid() {
			return "", ErrInvalidContext
		}
		value, err := codec.Protector.Seal(ctx, frame)
		if errors.Is(err, ErrKeyUnavailable) {
			return "", ErrKeyUnavailable
		}
		if err != nil {
			return "", ErrProtectionFailed
		}
		frame, err = avro.EncodeProtectedValue(value)
		if err != nil {
			return "", err
		}
	}
	return base64.StdEncoding.EncodeToString(frame), nil
}

// Decode reads at the same boundary used to encode the value.
func (codec Codec) Decode(ctx Context, blob string) (avro.Value, error) {
	if codec.Protector == nil {
		return codec.DecodeOptions.DecodeBlob(blob)
	}
	if !ctx.valid() {
		return avro.Value{}, ErrInvalidContext
	}
	frame, err := base64.StdEncoding.Strict().DecodeString(blob)
	if err != nil {
		return avro.Value{}, &avro.Error{Code: avro.CodeInvalidPayloadFraming, Message: "invalid base64 Avro frame"}
	}
	if !avro.IsProtectedValue(frame) {
		if base64.StdEncoding.EncodeToString(frame) != blob {
			return avro.Value{}, &avro.Error{Code: avro.CodeInvalidPayloadFraming, Message: "non-canonical base64 Avro frame"}
		}
		plain, err := codec.DecodeOptions.DecodeValue(frame)
		if err == nil && !codec.AllowPlainRead {
			return avro.Value{}, ErrProtectionRequired
		}
		return plain, err
	}
	if base64.StdEncoding.EncodeToString(frame) != blob {
		return avro.Value{}, &avro.Error{Code: avro.CodePayloadEnvelopeUnsupported, Message: "protected frame requires canonical base64"}
	}
	protected, err := avro.DecodeProtectedValue(frame)
	if err != nil {
		return avro.Value{}, err
	}
	plaintext, err := codec.Protector.Open(ctx, protected)
	if errors.Is(err, ErrKeyUnavailable) {
		return avro.Value{}, ErrKeyUnavailable
	}
	if err != nil {
		return avro.Value{}, ErrAuthenticationFailed
	}
	value, err := codec.DecodeOptions.DecodeValue(plaintext)
	if err != nil {
		return avro.Value{}, ErrPlaintextInvalid
	}
	return value, nil
}
