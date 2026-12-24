package durableworkflow

import "errors"

// ApplicationError is a failure with a portable type and retry decision.
// Details use the SDK payload mapping. Cause is available through Go's
// errors.Is and errors.As within the process.
//
// Any other error that an activity returns is reported with the type
// GoActivityFailure, and one that a workflow returns with GoWorkflowFailure.
type ApplicationError struct {
	Type         string
	Message      string
	NonRetryable bool
	Details      any
	Cause        error
}

func (err *ApplicationError) Error() string {
	return err.Message
}

// Unwrap returns the local cause of the application error.
func (err *ApplicationError) Unwrap() error {
	return err.Cause
}

// IsApplicationErrorType reports whether the first ApplicationError found
// by errors.As has the given nonempty, case-sensitive failure type.
func IsApplicationErrorType(err error, failureType string) bool {
	var application *ApplicationError
	return failureType != "" && errors.As(err, &application) &&
		application != nil && application.Type == failureType
}
