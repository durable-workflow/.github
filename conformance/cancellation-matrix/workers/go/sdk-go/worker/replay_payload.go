package worker

import (
	"context"
	"encoding/json"
	"errors"
	"unicode/utf8"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/payload"
)

// replayPayloadReader reads recorded values without altering their envelopes.
// The namespace comes from the registration or trusted offline caller. Every
// payload replay decodes, including those it only compares, uses the codec's
// DecodeOptions.
type replayPayloadReader struct {
	codec         payload.Codec
	namespace     string
	fetchExternal externalPayloadFetch
	arguments     *argumentCheck
}

func (r *Registration) payloadReader() replayPayloadReader {
	return replayPayloadReader{
		codec: r.payloadCodec, namespace: r.namespace, fetchExternal: r.fetchExternalPayload,
		arguments: &argumentCheck{mode: r.changedArguments, logger: r.logger, warned: &r.warnedArguments},
	}
}

func (r replayPayloadReader) read(boundary payload.Boundary, blob string) (avro.Value, error) {
	return r.codec.Decode(payload.Context{Namespace: r.namespace, Boundary: boundary}, blob)
}

func unsupportedFailureDetails() error {
	return &avro.Error{Code: avro.CodePayloadEnvelopeUnsupported, Message: "protected payload replay does not support failure details"}
}

func (r replayPayloadReader) handlerArgument(ctx context.Context, boundary payload.Boundary, codec string, arguments json.RawMessage, allowEmptyUnit bool) ([]byte, error) {
	if codec != "avro" {
		return nil, errors.New("Go handlers require Avro arguments")
	}
	var blob string
	if err := json.Unmarshal(arguments, &blob); err == nil {
		return r.argument(boundary, blob, allowEmptyUnit)
	}
	value, err := r.readEnvelope(ctx, boundary, arguments)
	if err != nil {
		return nil, err
	}
	return handlerArgumentFrame(value, allowEmptyUnit)
}

func (r replayPayloadReader) argument(boundary payload.Boundary, blob string, allowEmptyUnit bool) ([]byte, error) {
	value, err := r.read(boundary, blob)
	if err != nil {
		return nil, err
	}
	return handlerArgumentFrame(value, allowEmptyUnit)
}

func handlerArgumentFrame(value avro.Value, allowEmptyUnit bool) ([]byte, error) {
	items, ok := value.Items()
	if !ok {
		return nil, errors.New("Go handlers require exactly one input argument")
	}
	return positionalArgumentFrame(items, allowEmptyUnit)
}

func positionalArgumentFrame(items []avro.Value, allowEmptyUnit bool) ([]byte, error) {
	if len(items) == 0 && allowEmptyUnit {
		return avro.Marshal(dw.Unit{})
	}
	if len(items) != 1 {
		return nil, errors.New("Go handlers require exactly one input argument")
	}
	return avro.EncodeValue(items[0])
}

// externalPayloadFetch verifies the declared size and digest before returning
// the exact stored bytes.
type externalPayloadFetch func(context.Context, transport.ExternalPayloadReference) ([]byte, error)

func offlineReplayReader(options []ReplayOptions) (replayPayloadReader, error) {
	if len(options) == 0 {
		return replayPayloadReader{arguments: &argumentCheck{test: true}}, nil
	}
	config := options[0]
	reader := replayPayloadReader{codec: config.PayloadCodec, namespace: config.PayloadNamespace, arguments: &argumentCheck{
		test: true, accepted: config.AcceptChangedArguments, notCompared: config.ArgumentsNotCompared,
	}}
	if reader.codec.Protector != nil && (reader.namespace == "" || !utf8.ValidString(reader.namespace)) {
		return replayPayloadReader{}, payload.ErrInvalidContext
	}
	objects := config.ExternalPayloads
	if objects == nil {
		return reader, nil
	}
	reader.fetchExternal = func(ctx context.Context, ref transport.ExternalPayloadReference) ([]byte, error) {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		body, found := objects[ref.ID]
		if !found {
			return nil, errors.New("external_payload_not_found")
		}
		return body, ref.Verify(body)
	}
	return reader, nil
}

// payloadReferenceReadError identifies a no-outcome failure while resolving or
// opening a referenced object. The attempt can be retried with the original input.
type payloadReferenceReadError struct{ cause error }

func (err *payloadReferenceReadError) Error() string { return err.cause.Error() }
func (err *payloadReferenceReadError) Unwrap() error { return err.cause }

// replayEnvelope is the comparable identity found in the recorded wire
// envelope. The referenced bytes never replace that identity.
type replayEnvelope struct {
	blob      string
	reference transport.ExternalPayloadReference
}

// Export summaries use a bare string for inline bytes and a full envelope for
// a runtime reference. The corresponding terminal event carries an envelope.
func parseExportPayload(raw json.RawMessage) (replayEnvelope, error) {
	var blob string
	if err := json.Unmarshal(raw, &blob); err == nil {
		return replayEnvelope{blob: blob}, nil
	}
	envelope, err := parseReplayEnvelope(raw)
	if err != nil {
		return replayEnvelope{}, err
	}
	if envelope.reference.ID == "" {
		return replayEnvelope{}, errors.New("export payload requires a bare Avro blob or a runtime reference")
	}
	return envelope, nil
}

func parseReplayEnvelope(raw json.RawMessage) (replayEnvelope, error) {
	var envelope struct {
		avroEnvelope
		Provider json.RawMessage `json:"external_storage"`
	}
	if json.Unmarshal(raw, &envelope) != nil || envelope.Codec != "avro" {
		return replayEnvelope{}, errors.New("payload envelope requires the Avro codec")
	}
	if len(envelope.Provider) != 0 {
		return replayEnvelope{}, &payloadReferenceReadError{cause: errors.New("external_payload_unsupported")}
	}
	if len(envelope.External) == 0 {
		return replayEnvelope{blob: envelope.Blob}, nil
	}
	ref, err := transport.ParseExternalPayloadEnvelope(raw)
	if err != nil {
		return replayEnvelope{}, &payloadReferenceReadError{cause: err}
	}
	return replayEnvelope{reference: ref}, nil
}

func (r replayPayloadReader) readEnvelope(ctx context.Context, boundary payload.Boundary, raw json.RawMessage) (avro.Value, error) {
	envelope, err := parseReplayEnvelope(raw)
	if err != nil {
		return avro.Value{}, err
	}
	value, _, err := r.openEnvelope(ctx, boundary, envelope)
	return value, err
}

func (r replayPayloadReader) openEnvelope(ctx context.Context, boundary payload.Boundary, envelope replayEnvelope) (avro.Value, string, error) {
	blob := envelope.blob
	if envelope.reference.ID == "" {
		value, err := r.read(boundary, blob)
		return value, blob, err
	}
	if r.fetchExternal == nil {
		return avro.Value{}, "", &payloadReferenceReadError{cause: errors.New("external_payload_unsupported")}
	}
	body, err := r.fetchExternal(ctx, envelope.reference)
	if err != nil {
		return avro.Value{}, "", &payloadReferenceReadError{cause: err}
	}
	blob = string(body)
	value, err := r.read(boundary, blob)
	if err != nil {
		return avro.Value{}, "", &payloadReferenceReadError{cause: err}
	}
	return value, blob, nil
}
