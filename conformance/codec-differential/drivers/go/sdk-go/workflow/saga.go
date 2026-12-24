package workflow

import (
	"errors"
	"fmt"
	"strings"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// SagaOptions controls how Saga.Compensate handles a failing compensation.
type SagaOptions struct {
	// ContinueOnError runs every compensation even after one fails and
	// reports every failure. By default Compensate stops at the first one.
	ContinueOnError bool
}

// Saga records compensations for the steps of a workflow and runs them in
// reverse registration order. A compensation is ordinary workflow code, such
// as an activity or child workflow call, so the Saga adds no history of its
// own: replay matches the durable operations each compensation calls.
//
// Register a compensation after its forward step succeeds. Keep the Saga
// local to the workflow function: registrations are rebuilt on every replay.
// An activity's error reaches the workflow, and starts the compensation, only if
// it's final: see ActivityRetryPolicy.
// The zero value is ready to use with the default options. A Saga is not safe
// for concurrent use.
type Saga struct {
	options       SagaOptions
	compensations []sagaCompensation
	compensating  bool
	compensated   bool
	result        error
}

type sagaCompensation struct {
	name string
	run  func(Context) error
}

// NewSaga returns an empty Saga with the given options.
func NewSaga(options SagaOptions) *Saga {
	return &Saga{options: options}
}

// AddCompensation registers compensation under name, which identifies it in
// a *SagaCompensationError. Registration order starts at 1.
//
// AddCompensation panics if name is blank, compensation is nil, or Compensate
// has already been called: each is a programming error that replay would
// repeat.
func (saga *Saga) AddCompensation(name string, compensation func(Context) error) {
	switch {
	case strings.TrimSpace(name) == "":
		panic("workflow: saga compensation requires a name")
	case compensation == nil:
		panic("workflow: saga compensation " + name + " is nil")
	case saga.compensating || saga.compensated:
		panic("workflow: saga compensation " + name + " registered after Compensate")
	}
	saga.compensations = append(saga.compensations, sagaCompensation{name: name, run: compensation})
}

// Compensate runs the registered compensations in reverse registration order
// with ctx and returns the error the workflow should return.
//
// When every compensation succeeds, Compensate returns cause unchanged, which
// may be nil. When a compensation fails, it returns a *SagaCompensationError
// that wraps cause and records the failure. By default it stops at the first
// failed compensation. With SagaOptions.ContinueOnError it runs the rest and
// records every failure in the order they ran.
//
// Compensations run once. A later call returns the first call's result
// without running them again. Calling Compensate from a compensation panics.
// When the worker has suspended the workflow at a durable operation, as when
// cause is a forward step's suspension, Compensate returns that error at once
// without running anything. Return it promptly.
//
// If a forward step runs inside WithCancellationScope, call Compensate in a
// second scope with Shielded set, as in the example of WithCancellationScope.
// Otherwise a cancellation of the run interrupts the first compensation before
// it starts.
func (saga *Saga) Compensate(ctx Context, cause error) error {
	if saga.compensating {
		panic("workflow: Saga.Compensate called from a compensation")
	}
	if saga.compensated {
		return saga.result
	}
	if workflowcontext.Interrupted(ctx.state()) {
		// cause is the suspension of a forward step. The worker discards
		// this attempt, so there is nothing to compensate yet.
		return cause
	}
	saga.compensating = true
	var failures []SagaCompensationFailure
	for index := len(saga.compensations) - 1; index >= 0; index-- {
		compensation := saga.compensations[index]
		err := compensation.run(ctx)
		if err == nil {
			continue
		}
		if workflowcontext.Interrupted(ctx.state()) {
			saga.finish(err)
			return err
		}
		failures = append(failures, SagaCompensationFailure{
			Name: compensation.name, RegistrationOrder: index + 1, Err: err,
		})
		if !saga.options.ContinueOnError {
			break
		}
	}
	if len(failures) == 0 {
		saga.finish(cause)
	} else {
		saga.finish(&SagaCompensationError{Cause: cause, Failures: failures})
	}
	return saga.result
}

func (saga *Saga) finish(result error) {
	saga.compensating, saga.compensated, saga.result = false, true, result
}

// SagaCompensationFailure is one compensation that returned an error.
type SagaCompensationFailure struct {
	// Name is the name passed to AddCompensation.
	Name string
	// RegistrationOrder is the compensation's 1-based registration position.
	RegistrationOrder int
	// Err is the error the compensation returned.
	Err error
}

// SagaCompensationError reports compensations that failed while a Saga
// unwound the initiating failure in Cause.
//
// It unwraps to Cause only, so errors.Is and errors.As find the initiating
// failure. A workflow that returns it fails its run with the type and message
// of the initiating failure's *durableworkflow.ApplicationError, when it has
// one. After a cancellation, the run closes as cancelled, and names the first
// compensation failure as the error of its cleanup. Read all of them from
// Failures. A *CancellationError returned by a
// compensation is the exception: errors.Is and errors.As also find it, so a
// cancellation delivered during compensation keeps the run's cancelled
// outcome.
type SagaCompensationError struct {
	// Cause is the initiating failure passed to Compensate. It may be nil.
	Cause error
	// Failures lists each failed compensation in the order it ran.
	Failures []SagaCompensationFailure
}

func (err *SagaCompensationError) Error() string {
	var text strings.Builder
	if len(err.Failures) == 1 {
		failure := err.Failures[0]
		fmt.Fprintf(&text, "saga compensation %q (registration %d) failed: %v",
			failure.Name, failure.RegistrationOrder, failure.Err)
	} else {
		fmt.Fprintf(&text, "%d saga compensations failed", len(err.Failures))
		for index, failure := range err.Failures {
			separator := "; "
			if index == 0 {
				separator = ": "
			}
			fmt.Fprintf(&text, "%s%q (registration %d): %v",
				separator, failure.Name, failure.RegistrationOrder, failure.Err)
		}
	}
	if err.Cause != nil {
		fmt.Fprintf(&text, "; initiating failure: %v", err.Cause)
	}
	return text.String()
}

// Unwrap returns the initiating failure.
func (err *SagaCompensationError) Unwrap() error { return err.Cause }

// Is reports whether target is a *CancellationError returned by a
// compensation. errors.Is checks Cause through Unwrap.
func (err *SagaCompensationError) Is(target error) bool {
	if _, ok := target.(*CancellationError); !ok {
		return false
	}
	for _, failure := range err.Failures {
		if errors.Is(failure.Err, target) {
			return true
		}
	}
	return false
}

// As finds a *CancellationError in Cause or else in a compensation failure.
func (err *SagaCompensationError) As(target any) bool {
	cancellation, ok := target.(**CancellationError)
	if !ok {
		return false
	}
	if errors.As(err.Cause, cancellation) {
		return true
	}
	for _, failure := range err.Failures {
		if errors.As(failure.Err, cancellation) {
			return true
		}
	}
	return false
}
