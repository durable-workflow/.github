// Package payloadcrypto implements the Durable Workflow v1 payload protector
// using XChaCha20-Poly1305.
package payloadcrypto

import (
	"crypto/cipher"
	"crypto/rand"
	"errors"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/payload"
	"golang.org/x/crypto/chacha20poly1305"
)

// Key binds a public identity to one 256-bit key. Retain the same key bytes
// for a given ID for as long as a saved payload might need to be opened.
type Key struct {
	ID    string
	Bytes [chacha20poly1305.KeySize]byte
}

// Keyring is an immutable set of keys for a payload.Codec. It can be shared
// across goroutines. The zero value has no keys.
type Keyring struct {
	writerID string
	keys     map[string]cipher.AEAD
}

var _ payload.Protector = (*Keyring)(nil)

// x/crypto uses a 32-bit block counter even for XChaCha20.
const maxPlaintextBytes = (1 << 38) - 64

// NewKeyring copies the keys and selects writerID for new payloads. Pass an
// empty writerID for a reader-only keyring. To rotate keys, keep the old IDs
// and bytes and construct a new keyring with a different writer ID.
func NewKeyring(writerID string, keys []Key) (*Keyring, error) {
	ring := &Keyring{writerID: writerID, keys: make(map[string]cipher.AEAD, len(keys))}
	for _, key := range keys {
		if !avro.ValidProtectionKeyID(key.ID) {
			return nil, errors.New("invalid payload protection key ID")
		}
		if _, found := ring.keys[key.ID]; found {
			return nil, errors.New("duplicate payload protection key ID")
		}
		aead, err := chacha20poly1305.NewX(key.Bytes[:])
		if err != nil {
			return nil, payload.ErrProtectionFailed
		}
		ring.keys[key.ID] = aead
	}
	if writerID != "" && ring.keys[writerID] == nil {
		return nil, payload.ErrKeyUnavailable
	}
	return ring, nil
}

// Seal uses the active writer key and a fresh random nonce.
func (ring *Keyring) Seal(ctx payload.Context, plaintext []byte) (avro.ProtectedValue, error) {
	if ring == nil {
		return avro.ProtectedValue{}, payload.ErrKeyUnavailable
	}
	aead := ring.keys[ring.writerID]
	if aead == nil {
		return avro.ProtectedValue{}, payload.ErrKeyUnavailable
	}
	aad, err := ctx.AssociatedData(ring.writerID)
	if err != nil {
		return avro.ProtectedValue{}, err
	}
	if uint64(len(plaintext)) > maxPlaintextBytes {
		return avro.ProtectedValue{}, payload.ErrProtectionFailed
	}
	nonce := make([]byte, aead.NonceSize())
	if _, err := rand.Read(nonce); err != nil {
		return avro.ProtectedValue{}, payload.ErrProtectionFailed
	}
	return avro.ProtectedValue{KeyID: ring.writerID, Nonce: nonce, Ciphertext: aead.Seal(nil, nonce, plaintext, aad)}, nil
}

// Open authenticates a frame using the precise key and context it names.
func (ring *Keyring) Open(ctx payload.Context, frame avro.ProtectedValue) ([]byte, error) {
	if !avro.ValidProtectionKeyID(frame.KeyID) || len(frame.Nonce) != chacha20poly1305.NonceSizeX ||
		len(frame.Ciphertext) < chacha20poly1305.Overhead ||
		uint64(len(frame.Ciphertext)) > maxPlaintextBytes+chacha20poly1305.Overhead {
		return nil, &avro.Error{Code: avro.CodePayloadEnvelopeUnsupported, Message: "invalid protected Value v1 frame"}
	}
	if ring == nil {
		return nil, payload.ErrKeyUnavailable
	}
	aead := ring.keys[frame.KeyID]
	if aead == nil {
		return nil, payload.ErrKeyUnavailable
	}
	aad, err := ctx.AssociatedData(frame.KeyID)
	if err != nil {
		return nil, err
	}
	plaintext, err := aead.Open(nil, frame.Nonce, frame.Ciphertext, aad)
	if err != nil {
		return nil, payload.ErrAuthenticationFailed
	}
	return plaintext, nil
}
