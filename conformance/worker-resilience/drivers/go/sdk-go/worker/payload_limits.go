package worker

import "fmt"

type workerPayloadLimits struct {
	PayloadBytes    int `json:"max_payload_bytes"`
	CompletionBytes int `json:"max_workflow_task_completion_bytes"`
}

func (limits workerPayloadLimits) payload() int {
	if limits.PayloadBytes > 0 {
		return limits.PayloadBytes
	}
	return 2 << 20
}

func (limits workerPayloadLimits) completion() int {
	if limits.CompletionBytes > 0 {
		return limits.CompletionBytes
	}
	return limits.payload()
}

type workflowPayloadTooLarge struct {
	part  string
	bytes int
	limit int
}

func (err *workflowPayloadTooLarge) Error() string {
	return fmt.Sprintf("%s is %d bytes and exceeds the Server limit of %d bytes", err.part, err.bytes, err.limit)
}
