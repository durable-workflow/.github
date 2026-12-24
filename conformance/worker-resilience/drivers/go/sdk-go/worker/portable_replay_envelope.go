package worker

import (
	"encoding/json"
	"errors"

	"go.durable-workflow.com/sdk/internal/historyexport"
)

const portableHistorySchema = historyexport.PortableSchema

func decodeReplayExport(wire []byte, options []ReplayOptions) (*exportedHistoryBundle, bool, error) {
	bundle := &exportedHistoryBundle{}
	if err := json.Unmarshal(wire, bundle); err != nil {
		return nil, false, err
	}
	if bundle.Schema != portableHistorySchema && bundle.ReplayBody == nil {
		if bundle.Schema != "durable-workflow.v2.history-export" || (bundle.Version != 2 && bundle.Version != 3) {
			return nil, false, errors.New("unsupported workflow history export version")
		}
		return bundle, false, nil
	}
	var signingKey string
	if len(options) == 1 {
		signingKey = options[0].SigningKey
	}
	if _, err := historyexport.VerifyPortableEnvelope(wire, signingKey); err != nil {
		return nil, false, err
	}
	body := &exportedHistoryBundle{}
	if err := json.Unmarshal(bundle.ReplayBody, body); err != nil {
		return nil, false, err
	}
	for i, event := range body.Events {
		if event.Type == "" || (event.Kind != "" && event.Kind != event.Type) || event.Sequence != i+1 ||
			len(event.Payload) == 0 || event.Payload[0] != '{' {
			return nil, false, errors.New("portable workflow history requires ordered events with matching types and object payloads")
		}
	}
	return body, true, nil
}

func verifyLegacyReplayEnvelope(wire []byte, signingKey string) error {
	return historyexport.VerifyLegacyEnvelope(wire, signingKey)
}
