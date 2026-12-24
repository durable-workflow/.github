package worker

import (
	"fmt"

	"go.durable-workflow.com/sdk/avro"
)

// uncoveredStep ends a run whose workflow asks for a step that payload
// protection doesn't cover. Its payload would leave the worker readable. A
// retry of the task can't change that, so the run fails.
type uncoveredStep struct {
	steps string
	verb  string
}

func (err *uncoveredStep) Error() string {
	return fmt.Sprintf("Payload protection doesn't cover %s, so this workflow can't %s one while protection is on.", err.steps, err.verb)
}

func (err *uncoveredStep) Unwrap() error {
	return &avro.Error{Code: avro.CodePayloadEnvelopeUnsupported, Message: err.steps + " do not support payload protection"}
}

// refuseUncovered ends the run at a new step that payload protection doesn't
// cover. It returns nil for a worker without protection.
func (r *workflowReplay) refuseUncovered(steps, verb string) error {
	if r.reader.codec.Protector == nil {
		return nil
	}
	if r.observing {
		return r.yield(nil)
	}
	r.fault = &uncoveredStep{steps: steps, verb: verb}
	return r.fault
}
