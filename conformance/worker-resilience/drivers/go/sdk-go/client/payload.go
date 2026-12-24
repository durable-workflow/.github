package client

import (
	"errors"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/payload"
)

func (c *Client) payloadContext(boundary payload.Boundary) payload.Context {
	return payload.Context{Namespace: c.http.Namespace(), Boundary: boundary}
}

func (c *Client) encodeArguments(boundary payload.Boundary, arguments []any) (payloadEnvelope, error) {
	value, err := avro.ValueOf(arguments)
	if err != nil {
		return payloadEnvelope{}, err
	}
	blob, err := c.payloadCodec.Encode(c.payloadContext(boundary), value)
	if err != nil {
		return payloadEnvelope{}, err
	}
	return payloadEnvelope{Codec: "avro", Blob: blob}, nil
}

func (c *Client) decodePayload(operation, code string, boundary payload.Boundary, blob string, result any) error {
	value, err := c.payloadCodec.Decode(c.payloadContext(boundary), blob)
	if err == nil {
		err = value.Decode(result)
	}
	if err == nil {
		return nil
	}
	if errors.Is(err, &avro.Error{Code: avro.CodePayloadEnvelopeUnsupported}) {
		code = string(avro.CodePayloadEnvelopeUnsupported)
	}
	for _, failure := range []error{payload.ErrProtectionRequired, payload.ErrKeyUnavailable, payload.ErrAuthenticationFailed, payload.ErrPlaintextInvalid} {
		if errors.Is(err, failure) {
			code = failure.Error()
			break
		}
	}
	return wrapError(c.http, operation, code, err)
}
