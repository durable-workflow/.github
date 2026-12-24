package worker

import (
	"encoding/json"
	"slices"

	"go.durable-workflow.com/sdk/internal/transport"
)

// avroJSONFlag is the Avro JSON capability a worker offers at registration,
// for workflow-task responses or activity arguments, or empty.
type avroJSONFlag string

// avroJSONResponsesFlag picks the responses flag to offer.
// avro_json_workflow_task_responses_v2 keeps each map in its stored order both
// ways (server#1794).
func avroJSONResponsesFlag(eligible bool, advertised json.RawMessage) avroJSONFlag {
	return offerAvroJSON(eligible, advertised, transport.AvroJSONWorkflowTaskResponsesV2)
}

// avroJSONArgumentsFlag picks the activity-arguments flag to offer.
func avroJSONArgumentsFlag(eligible bool, advertised json.RawMessage) avroJSONFlag {
	return offerAvroJSON(eligible, advertised, transport.AvroJSONActivityArgumentsV2)
}

func offerAvroJSON(eligible bool, advertised json.RawMessage, name string) avroJSONFlag {
	if !eligible || !transport.AvroJSONAdvertisedVersion(advertised, 2) {
		return ""
	}
	return avroJSONFlag(name)
}

// confirmed reports whether a registration reply confirms the offered flag:
// its descriptor, and the flag itself when the reply lists its capabilities.
func (flag avroJSONFlag) confirmed(descriptor json.RawMessage, capabilities []string) bool {
	return flag != "" && transport.AvroJSONAdvertisedVersion(descriptor, 2) &&
		(capabilities == nil || slices.Contains(capabilities, string(flag)))
}
