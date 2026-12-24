package client

import (
	"context"
	"errors"
	"net/http"
	"net/url"
	"reflect"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/payload"
)

// Query asks a selected run for a typed observation.
func Query[In, Out, RunOut any](ctx context.Context, h *Handle[RunOut], ref durableworkflow.QueryRef[In, Out], input In) (Out, error) {
	const operation = "query workflow"
	var result Out
	if h == nil || h.client == nil || h.client.http == nil || !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return result, errors.New("query requires a selected workflow run")
	}
	name := names.TrimWire(ref.Name())
	if !names.Valid(name) || reflect.TypeFor[In]().Kind() != reflect.Struct {
		return result, errors.New("query requires a valid wire name and one input struct")
	}
	arguments, err := h.client.encodeArguments(payload.QueryInput, []any{input})
	if err != nil {
		return result, err
	}
	request := struct {
		Input payloadEnvelope `json:"input"`
	}{Input: arguments}
	if err := h.client.offloadInputs(ctx, operation, &request, &request.Input); err != nil {
		return result, err
	}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID) + "/query/" + url.PathEscape(name)
	var response struct {
		WorkflowID string          `json:"workflow_id"`
		RunID      string          `json:"run_id"`
		QueryName  string          `json:"query_name"`
		Result     payloadEnvelope `json:"result_envelope"`
	}
	if err := h.client.request(ctx, operation, http.MethodPost, path, request, &response); err != nil {
		return result, err
	}
	if response.WorkflowID != h.WorkflowID || response.RunID != h.RunID || response.QueryName != name {
		return result, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_query_receipt"}
	}
	if response.Result.ExternalStorage != nil || response.Result.referenceError != nil {
		return result, wrapError(h.client.http, operation, "external_payload_unsupported", response.Result.referenceError)
	}
	if response.Result.Codec != "avro" {
		return result, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "unsupported_payload_codec"}
	}
	blob := response.Result.Blob
	if response.Result.External != nil {
		// A worker can store a large query result by reference.
		data, err := h.client.fetchExternalPayload(ctx, response.Result.reference)
		if err != nil {
			return result, err
		}
		blob = string(data)
	}
	err = h.client.decodePayload(operation, "invalid_query_result", payload.QueryResult, blob, &result)
	return result, err
}
