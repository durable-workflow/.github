package worker

import "go.durable-workflow.com/sdk/internal/historyexport"

// decodeHistoryJSON preserves JSON numbers and refuses duplicate members and
// invalid Unicode before the decoder can silently replace it.
func decodeHistoryJSON(raw []byte) (any, error) {
	return historyexport.Decode(raw)
}

// encodeHistoryCanonicalJSON writes json-recursive-ksort-v1.
func encodeHistoryCanonicalJSON(value any) ([]byte, error) {
	return historyexport.EncodeCanonical(value)
}
