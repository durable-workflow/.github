package worker

import (
	"errors"
	"net/http"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/transport"
	"go.durable-workflow.com/sdk/worker/internal/failure"
)

// causeReaderRequiredReason is the Server's refusal of a history page that
// retains activity failure causes to a worker whose current registration
// does not read them. The page is not retried: the workflow task fails.
const causeReaderRequiredReason = failure.ReasonReaderRequired

func causeReaderRequired(err error) bool {
	var refused *transport.Error
	return errors.As(err, &refused) && refused.StatusCode == http.StatusConflict && refused.Code == causeReaderRequiredReason
}

func recordedActivityCauses(event historyEvent, raw []byte) ([]dw.ActivityFailureCause, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	causes, err := decodeActivityCauses(raw)
	if err != nil {
		return nil, &workflowHistoryDecodeError{event: event.Kind, sequence: event.Sequence, cause: err}
	}
	return causes, nil
}

func decodeActivityCauses(raw []byte) ([]dw.ActivityFailureCause, error) {
	decoded, err := decodeHistoryJSON(raw)
	if err != nil {
		return nil, err
	}
	entries, ok := decoded.([]any)
	if !ok || len(entries) < 1 || len(entries) > 8 {
		return nil, errors.New("recorded activity causes must contain one to eight entries")
	}
	causes := make([]dw.ActivityFailureCause, 0, len(entries))
	encodedSize := len("[]") + len(entries) - 1 // Array brackets and entry separators.
	for _, entry := range entries {
		fields, _ := entry.(map[string]any)
		kind, typeOK := fields["type"].(string)
		message, messageOK := fields["message"].(string)
		if len(fields) != 2 || !typeOK || !messageOK || len(kind) < 1 || len(kind) > 128 || len(message) < 1 || len(message) > 2048 {
			return nil, errors.New("recorded activity cause requires a type and message within the UTF-8 byte limits")
		}
		encodedSize += len(`{"type":"","message":""}`) + historyStringContentsSize(kind) + historyStringContentsSize(message)
		causes = append(causes, dw.ActivityFailureCause{Type: kind, Message: message})
	}
	if encodedSize > 16384 {
		return nil, errors.New("recorded activity causes exceed 16384 encoded bytes")
	}
	return causes, nil
}

// The cause limit uses compact JSON with literal Unicode and solidus.
func historyStringContentsSize(value string) int {
	size := len(value)
	for _, char := range value {
		switch char {
		case '"', '\\', '\b', '\f', '\n', '\r', '\t':
			size++
		default:
			if char < 0x20 {
				size += 5
			}
		}
	}
	return size
}
