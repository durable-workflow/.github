package client

import (
	"errors"

	"go.durable-workflow.com/sdk/internal/transport"
)

// Error reports a failed request to the Server. Code is the Server's reason
// when one is available, or a stable SDK code such as
// invalid_execution_identity. StatusCode is zero when the Server sent no
// response. Client failures expose context cancellation and deadlines
// through errors.Is.
//
// A request failure returned by the worker package also matches *Error with
// errors.As.
type Error struct {
	// Operation is the request operation that failed.
	Operation string
	// Endpoint is the configured Server base URL.
	Endpoint string
	// Code is the Server's reason or a stable SDK code.
	Code string
	// StatusCode holds the HTTP status when available.
	StatusCode int
	// RetryAfterSeconds carries the Server's minimum retry delay when supplied.
	RetryAfterSeconds int
	// Detail says why the request got no answer, such as a refused connection,
	// or how the run that Result waits for ended: with the message of its failure,
	// or with the reason it was stopped for and the error of a failed cleanup.
	Detail string
	cause  error
	// unanswered says that repeating the read can help.
	unanswered bool
}

func (err *Error) Error() string {
	return transport.Describe(err.Operation, err.Endpoint, err.Code, err.Detail, err.StatusCode)
}

// Unwrap returns the retained cause.
func (err *Error) Unwrap() error {
	return err.cause
}

func init() {
	transport.Public = func(source *transport.Error, target any) bool {
		destination, ok := target.(**Error)
		if ok {
			*destination = publicError(source, source.Unwrap())
		}
		return ok
	}
}

func publicError(source *transport.Error, cause error) *Error {
	return &Error{
		Operation: source.Operation, Endpoint: source.Endpoint, Code: source.Code,
		StatusCode: source.StatusCode, RetryAfterSeconds: source.RetryAfterSeconds, Detail: source.Detail, cause: cause,
		unanswered: source.Unanswered(),
	}
}

// clientError keeps only the SDK fields and a context cause of an HTTP failure.
func clientError(err error) error {
	converted := transport.ClientError(err)
	var request *transport.Error
	if errors.As(converted, &request) && error(request) == converted {
		return publicError(request, request.Unwrap())
	}
	return converted
}

func wrapError(http *transport.HTTP, operation, code string, cause error) *Error {
	return &Error{Operation: operation, Endpoint: http.Endpoint(), Code: code, cause: cause}
}
