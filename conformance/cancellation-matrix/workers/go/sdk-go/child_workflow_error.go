package durableworkflow

// ChildWorkflowError is a child workflow's recorded terminal failure.
// ClosedReason distinguishes failure, cancellation, termination and timeout. A
// cancelled child whose cleanup failed or took too long has
// [ClosedReasonCleanupFailed] or [ClosedReasonCleanupTimedOut].
type ChildWorkflowError struct {
	WorkflowType string
	InstanceID   string
	RunID        string
	CallID       string
	FailureID    string
	ClosedReason ClosedReason
	Cause        *ApplicationError
}

func (*ChildWorkflowError) Error() string { return "child workflow failed" }

// Unwrap exposes the portable application failure when the child recorded one.
func (err *ChildWorkflowError) Unwrap() error {
	if err == nil || err.Cause == nil {
		return nil
	}
	return err.Cause
}
