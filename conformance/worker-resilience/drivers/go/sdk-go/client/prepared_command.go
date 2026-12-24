package client

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"unicode/utf8"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/payload"
)

const preparedCommandSchema = "durable-workflow.go.prepared-command/v1"

// ErrPreparedCommandRequired reports that a protected keyed command must be
// prepared once and submitted with the original payload.
var ErrPreparedCommandRequired = errors.New("protected keyed commands require a prepared request")

type preparedCommand struct {
	Schema         string           `json:"schema"`
	Operation      string           `json:"operation"`
	Boundary       payload.Boundary `json:"boundary"`
	Namespace      string           `json:"namespace"`
	EndpointDigest string           `json:"endpoint_sha256"`
	WorkflowID     string           `json:"workflow_id"`
	RunID          string           `json:"run_id"`
	Name           string           `json:"name"`
	RequestID      string           `json:"request_id"`
	Input          payloadEnvelope  `json:"input"`
	protected      bool
}

func newPreparedCommand(c *Client, operation string, boundary payload.Boundary, workflowID, runID, name, requestID string, input payloadEnvelope) preparedCommand {
	return preparedCommand{
		Schema: preparedCommandSchema, Operation: operation, Boundary: boundary,
		Namespace: c.http.Namespace(), EndpointDigest: endpointDigest(c),
		WorkflowID: workflowID, RunID: runID, Name: name, RequestID: requestID,
		Input: input, protected: c.payloadCodec.Protector != nil,
	}
}

func endpointDigest(c *Client) string {
	sum := sha256.Sum256([]byte(c.http.Endpoint()))
	return hex.EncodeToString(sum[:])
}

func readPreparedCommand(raw []byte, operation string, boundary payload.Boundary, validRequestID func(string) bool) (preparedCommand, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	var command preparedCommand
	if err := decoder.Decode(&command); err != nil {
		return preparedCommand{}, errors.New("invalid prepared command document")
	}
	if err := decoder.Decode(new(json.RawMessage)); err != io.EOF {
		return preparedCommand{}, errors.New("invalid prepared command document")
	}
	digest, err := hex.DecodeString(command.EndpointDigest)
	if err != nil || len(digest) != sha256.Size || hex.EncodeToString(digest) != command.EndpointDigest ||
		command.Schema != preparedCommandSchema || command.Operation != operation || command.Boundary != boundary ||
		!validPreparedNamespace(command.Namespace) || !workflowIDPattern.MatchString(command.WorkflowID) ||
		!validPreparedRun(command.RunID) || !validPreparedName(command.Name) || !validRequestID(command.RequestID) {
		return preparedCommand{}, errors.New("invalid prepared command identity")
	}
	if command.Input.Codec != "avro" || command.Input.ExternalStorage != nil {
		return preparedCommand{}, errors.New("invalid prepared command payload envelope")
	}
	if command.Input.External != nil {
		if command.Input.referenceError != nil {
			return preparedCommand{}, command.Input.referenceError
		}
		// Persist and send the same reference fields the client validated.
		var fields map[string]json.RawMessage
		if err := json.Unmarshal(*command.Input.External, &fields); err != nil {
			return preparedCommand{}, err
		}
		canonical, err := json.Marshal(fields)
		if err != nil {
			return preparedCommand{}, err
		}
		raw := json.RawMessage(canonical)
		command.Input.External = &raw
		return command, nil
	}
	command.protected, err = validatePreparedFrame(command.Input.Blob, avro.DecodeOptions{})
	if err != nil {
		return preparedCommand{}, err
	}
	return command, nil
}

func validPreparedRun(runID string) bool {
	return runID != "" && runID != "." && runID != ".." && utf8.ValidString(runID)
}

func validPreparedNamespace(namespace string) bool {
	return namespace != "" && utf8.ValidString(namespace)
}

func validPreparedName(name string) bool {
	return names.Valid(name) && names.TrimWire(name) == name && name != "." && name != ".."
}

// validatePreparedFrame checks a prepared command's input frame. A saved
// document is read before any client is known, so its inline input is
// checked within the default DecodeOptions; referenced input is checked with
// the submitting client's codec options.
func validatePreparedFrame(blob string, decode avro.DecodeOptions) (bool, error) {
	frame, err := base64.StdEncoding.Strict().DecodeString(blob)
	if err != nil || base64.StdEncoding.EncodeToString(frame) != blob {
		return false, errors.New("invalid prepared command Avro frame")
	}
	if avro.IsProtectedValue(frame) {
		_, err := avro.DecodeProtectedValue(frame)
		return true, err
	}
	value, err := decode.DecodeValue(frame)
	if err != nil {
		return false, err
	}
	if _, array := value.Items(); !array {
		return false, errors.New("prepared command input must be an Avro array")
	}
	return false, nil
}

func (p preparedCommand) marshal() ([]byte, error) {
	if p.Schema != preparedCommandSchema {
		return nil, errors.New("prepared command has no request")
	}
	return json.Marshal(p)
}

func (p preparedCommand) offload(ctx context.Context, c *Client) (preparedCommand, error) {
	if err := p.checkClient(ctx, c); err != nil {
		return preparedCommand{}, err
	}
	if p.Input.External != nil {
		return p, nil
	}
	const operation = "discover prepared command payload storage"
	var discovery struct {
		Namespace transport.ExternalPayloadNamespace `json:"namespace"`
	}
	if err := c.request(ctx, operation, http.MethodGet, "/api/cluster/info", nil, &discovery); err != nil {
		return preparedCommand{}, err
	}
	if !discovery.Namespace.AvailableFor(p.Namespace) {
		return preparedCommand{}, wrapError(c.http, operation, "external_payload_unavailable", nil)
	}
	reference, wire, err := c.http.UploadExternalPayload(ctx, discovery.Namespace.Storage.Transport, p.Input.Blob)
	if err != nil {
		return preparedCommand{}, clientError(err)
	}
	p.Input = payloadEnvelope{Codec: "avro", External: &wire, reference: reference}
	return p, nil
}

func (p preparedCommand) checkClient(ctx context.Context, c *Client) error {
	if p.Schema != preparedCommandSchema || c == nil || c.http == nil {
		return errors.New("submit requires a prepared command and a configured client")
	}
	if c.http.Namespace() != p.Namespace || endpointDigest(c) != p.EndpointDigest {
		return errors.New("prepared command belongs to a different Server or namespace")
	}
	protected := p.protected
	if p.Input.External != nil {
		data, err := c.fetchExternalPayload(ctx, p.Input.reference)
		if err != nil {
			return err
		}
		protected, err = validatePreparedFrame(string(data), c.payloadCodec.DecodeOptions)
		if err != nil {
			return err
		}
	}
	if protected && c.payloadCodec.Protector == nil {
		return &avro.Error{Code: avro.CodePayloadEnvelopeUnsupported, Message: "prepared command requires a protected payload client"}
	}
	if !protected && c.payloadCodec.Protector != nil {
		return payload.ErrProtectionRequired
	}
	return nil
}
