package durableworkflow

// ActivityError is a terminal failure returned by a recorded workflow activity.
// Cause carries the application failure from Server history. A terminal timeout
// sets TimeoutKind and TimeoutMessage and leaves Cause nil.
type ActivityError struct {
	ActivityType        string
	ActivityExecutionID string
	AttemptID           string
	FailureID           string
	// TimeoutKind is the recorded deadline kind for a terminal timeout.
	TimeoutKind TimeoutKind
	// TimeoutMessage is the diagnostic from the timeout event, when recorded.
	TimeoutMessage string

	Cause *ApplicationError
	// Causes contains the recorded portable causes in immediate-first order.
	// Cause holds the top-level type, retry decision, and details.
	Causes []ActivityFailureCause
}

// ActivityFailureCause is a descriptive cause retained for a remote failure.
type ActivityFailureCause struct {
	Type    string
	Message string
}

func (*ActivityError) Error() string { return "workflow activity failed" }

// Unwrap exposes the recorded application failure to errors.As.
func (err *ActivityError) Unwrap() error {
	if err == nil || err.Cause == nil {
		return nil
	}
	return err.Cause
}
