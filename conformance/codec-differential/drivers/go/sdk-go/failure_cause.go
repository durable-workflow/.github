package durableworkflow

// FailureCause is a portable, application-authored cause of a remote
// activity failure. Set it as the Cause of the ApplicationError an activity
// returns, and chain further causes through its own Cause field:
//
//	return dw.Unit{}, &dw.ApplicationError{
//		Type:    "ledger.limit_exceeded",
//		Message: "The ledger limit was exceeded",
//		Cause: &dw.FailureCause{
//			Type:    "ledger.storage_busy",
//			Message: "Storage busy",
//			Cause:   &dw.FailureCause{Type: "ledger.connection_reset", Message: "Connection reset"},
//		},
//	}
//
// When the Server advertises the v1 activity failure cause chain, the worker
// sends each consecutive FailureCause below the reported ApplicationError as
// one record, immediate cause first. The reported ApplicationError is the
// innermost one in the error's wrap chain. Workflow code reads the records
// from ActivityError.Causes. A Server does so when it runs
// with DW_ACTIVITY_FAILURE_CAUSES_ENABLED=true. Upgrade the workflow
// workers before you turn it on. A worker with a payload Protector sends no
// causes.
//
// A cause is descriptive only. It never changes the reported type, message,
// details or retry decision, and a retry policy's NonRetryableErrorTypes
// never match it. Go type names, stack traces and other errors are never
// sent.
//
// The list stops at the first link that is not a *FailureCause, including a
// wrapper from fmt.Errorf and any error that unwraps to several errors, such
// as one from errors.Join: no branch of a multiple unwrap is followed. It also
// stops after the Server's maximum number of causes, and at the first cause
// whose Type or Message is empty, whitespace only, not valid UTF-8, contains
// U+0000 or is longer than the advertised byte limit.
// The list ends before a cause that would make its compact JSON encoding
// larger than the advertised size. Strings are never trimmed or truncated,
// and an empty list is not sent. Workers with a payload protector send no
// causes.
type FailureCause struct {
	// Type is a stable, application-defined failure type.
	Type string
	// Message describes the cause. It is retained in history as plain text.
	Message string
	// Cause is the next cause, usually another *FailureCause.
	Cause error
}

// Error returns the cause message.
func (cause *FailureCause) Error() string {
	if cause == nil {
		return ""
	}
	return cause.Message
}

// Unwrap returns the next cause.
func (cause *FailureCause) Unwrap() error {
	if cause == nil {
		return nil
	}
	return cause.Cause
}
