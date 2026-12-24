package client

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"

	"go.durable-workflow.com/sdk/internal/historyexport"
)

// PortableHistoryOptions configures ExportPortableHistory.
type PortableHistoryOptions struct {
	// SigningKey is the Server's history export signing key. When set, the
	// export must carry a valid HMAC-SHA256 signature. When empty, a signed
	// export is refused because its signature cannot be checked.
	SigningKey string
}

// ExportPortableHistory returns the selected run's history as a portable
// history envelope, schema durable-workflow.portable.history-export revision
// 1. It is the only export of a run that retains activity failure causes:
// the Server refuses an ordinary bundle export of such a run with Code
// "history_export_portable_envelope_required" and HTTP status 409.
//
// Before returning, it checks that the envelope has exactly the members
// schema, schema_version, replay_body and integrity, the schema and
// revision, the json-recursive-ksort-v1 SHA-256 checksum over the outer
// object (and the signature when SigningKey is set), a complete, unredacted
// replay body, and the selected workflow and run IDs. A failed check returns
// an *Error with Code "invalid_portable_history_export".
//
// The returned bytes are the Server's response, unchanged. Pass them to
// worker.ReplayExport, or to worker.ReplayExportWithOptions with the same
// signing key. Responses are limited to 16 MiB.
func (h *Handle[Out]) ExportPortableHistory(ctx context.Context, options PortableHistoryOptions) ([]byte, error) {
	const operation = "export portable workflow history"
	if h == nil || h.client == nil || h.client.http == nil {
		return nil, errors.New("portable history export requires a configured handle")
	}
	if !workflowIDPattern.MatchString(h.WorkflowID) || h.RunID == "" {
		return nil, &Error{Operation: operation, Endpoint: h.client.http.Endpoint(), Code: "invalid_execution_identity"}
	}
	query := url.Values{"schema": {historyexport.PortableSchema}, "schema_version": {"1"}}
	path := "/api/workflows/" + url.PathEscape(h.WorkflowID) + "/runs/" + url.PathEscape(h.RunID) +
		"/history/export?" + query.Encode()
	var envelope json.RawMessage
	if err := h.client.request(ctx, operation, http.MethodGet, path, nil, &envelope); err != nil {
		return nil, err
	}
	body, err := historyexport.VerifyPortableEnvelope(envelope, options.SigningKey)
	if err != nil {
		return nil, wrapError(h.client.http, operation, "invalid_portable_history_export", err)
	}
	workflow, _ := body["workflow"].(map[string]any)
	if workflow["instance_id"] != h.WorkflowID || workflow["run_id"] != h.RunID {
		return nil, wrapError(h.client.http, operation, "invalid_portable_history_export",
			errors.New("portable history export names another workflow run"))
	}
	return envelope, nil
}
