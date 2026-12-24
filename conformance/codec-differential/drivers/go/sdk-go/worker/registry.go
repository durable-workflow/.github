// Package worker registers handlers for Durable Workflow tasks.
//
// For SIGTERM, pass a context from signal.NotifyContext to Worker.Run.
// Alternatively, call Worker.Stop with a context that bounds the wait.
// Shutdown stops polling and gives active callbacks the configured grace
// period before cancelling them. The default 20-second grace leaves time
// for callback cleanup and fenced reporting within a 30-second process
// grace period. A callback that still runs after cancellation loses its
// local slot and the Server recovers the attempt when its lease expires.
//
// # Slots
//
// A worker runs up to 10 workflow tasks and 10 activities at once. Change that
// with Config.MaxConcurrentWorkflowTasks and Config.MaxConcurrentActivityTasks.
// Handlers, the metrics recorder, the logger and the payload protector must be
// safe for concurrent use.
//
// # When the Server is away
//
// A worker keeps running while the Server restarts or the network fails. It
// keeps the result of a finished activity or workflow task and sends it again
// until the Server answers or the task's lease ends, which is up to 5 minutes for
// an activity. If only the Server's answer was lost, the result is still recorded
// once.
//
// A stopping worker sends the result of a finished activity until
// Config.ShutdownTimeout ends, and for at least 5 seconds. If the Server never
// takes it, Run and Stop return an error that names the activity.
//
// A token that the Server refuses stops a starting worker at once. A running
// worker logs an error and tries again. When one kind of request has been refused
// for 5 minutes, Run returns a *TokenRefusedError. Config.RefusedTokenTimeout
// changes that time.
//
// # Replay tests
//
// Before you deploy changed workflow code, replay recorded histories with it. Use
// ReplayExport for one export and ReplayDirectory for a directory of them. A
// step that changed fails the replay, and so does a step whose arguments
// changed:
//
//	The arguments of activity "charge" (step 1) differ from the recorded ones (recorded -> now):
//	  [0].amount: 4200 -> 0
//
// This finds, for example, a renamed input field, which an open run reads as
// empty. If you changed the arguments on purpose, name the activity in
// ReplayOptions.AcceptChangedArguments. A running worker holds such a run until
// you deploy code that fits and repair the run. Config.ChangedArguments changes
// that.
//
// RunWorkflowInProcess runs a workflow with activity fakes and a virtual clock,
// without a Server, and returns a history that you can keep for replay.
package worker

import (
	"context"
	"errors"
	"fmt"
	"math"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"sync"
	"unicode/utf8"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/names"
)

// RegistrationSite identifies the call to a registration function.
type RegistrationSite struct {
	File string
	Line int
}

// String returns the source file and line of the registration call.
func (site RegistrationSite) String() string {
	return fmt.Sprintf("%s:%d", site.File, site.Line)
}

// RegistrationError describes a refused registration. On a collision,
// Original identifies the registration that already owns the name.
type RegistrationError struct {
	Name string
	// Kind identifies the workflow, activity, or command that was refused.
	Kind     string
	Site     RegistrationSite
	Original *RegistrationSite
	reason   string
}

func (err *RegistrationError) Error() string {
	if err.Original != nil {
		return fmt.Sprintf("%s registration %q at %s collides with %s", err.Kind, err.Name, err.Site, err.Original)
	}
	return fmt.Sprintf("%s registration %q at %s: %s", err.Kind, err.Name, err.Site, err.reason)
}

type registeredHandler[C any] struct {
	site             RegistrationSite
	unitInput        bool
	validateArgument func([]byte) error
	execute          func(C, []byte, func(func())) ([]byte, error)
}

func (handler registeredHandler[C]) call(ctx C, frame []byte) ([]byte, error) {
	return handler.execute(ctx, frame, nil)
}

type handlerInputError struct{ cause error }

func (err *handlerInputError) Error() string { return err.cause.Error() }
func (err *handlerInputError) Unwrap() error { return err.cause }

type handlerOutputError struct{ cause error }

func (err *handlerOutputError) Error() string { return err.cause.Error() }
func (err *handlerOutputError) Unwrap() error { return err.cause }

func boundedHandlerText(text string, limit int) string {
	var result strings.Builder
	for _, char := range text {
		if result.Len()+utf8.RuneLen(char) > limit {
			break
		}
		result.WriteRune(char)
	}
	return result.String()
}

// handlerFrames decodes handler argument frames. The worker builds each frame
// by re-encoding part of a payload that its codec already decoded within the
// configured DecodeOptions, so the value count is not limited a second time:
// a raised limit must reach the handler too. The encoder bounds the depth.
var handlerFrames = avro.DecodeOptions{MaxValues: math.MaxInt}

func bindHandler[C, In, Out any](site RegistrationSite, handler func(C, In) (Out, error)) registeredHandler[C] {
	decode := func(frame []byte) (In, error) {
		var in In
		if err := handlerFrames.Unmarshal(frame, &in); err != nil {
			return in, &handlerInputError{cause: err}
		}
		return in, nil
	}
	return registeredHandler[C]{site: site, unitInput: reflect.TypeFor[In]() == reflect.TypeFor[durableworkflow.Unit](), validateArgument: func(frame []byte) error {
		_, err := decode(frame)
		return err
	}, execute: func(ctx C, frame []byte, run func(func())) ([]byte, error) {
		in, err := decode(frame)
		if err != nil {
			return nil, err
		}
		var out Out
		invoke := func() { out, err = handler(ctx, in) }
		if run == nil {
			invoke()
		} else {
			run(invoke)
		}
		if err != nil {
			return nil, err
		}
		result, err := avro.Marshal(out)
		if err != nil {
			return nil, &handlerOutputError{cause: err}
		}
		return result, nil
	}}
}

// Registry holds the handlers for one worker. Its zero value is ready to use.
// Use a fresh registry to correct a refused registration before startup.
type Registry struct {
	mu         sync.RWMutex
	activities map[string]registeredHandler[context.Context]
	workflows  map[string]*registeredWorkflow
	firstError *RegistrationError
}

// RegisterActivity binds an activity to a handler.
// The input type must be a struct. A refusal preserves all registered
// handlers and prevents the registry from supplying a startup declaration.
func RegisterActivity[In, Out any](
	registry *Registry,
	ref durableworkflow.ActivityRef[In, Out],
	handler func(context.Context, In) (Out, error),
) error {
	_, file, line, _ := runtime.Caller(1)
	return registerActivity(registry, ref, handler, ActivityRegistrationOptions{}, RegistrationSite{File: file, Line: line})
}

// ActivityRegistrationOptions configures RegisterActivityWithOptions.
type ActivityRegistrationOptions struct {
	// Aliases are additional wire names served by the same handler.
	Aliases []string
}

// RegisterActivityWithOptions binds an activity to a handler with aliases.
func RegisterActivityWithOptions[In, Out any](
	registry *Registry,
	ref durableworkflow.ActivityRef[In, Out],
	handler func(context.Context, In) (Out, error),
	options ActivityRegistrationOptions,
) error {
	_, file, line, _ := runtime.Caller(1)
	return registerActivity(registry, ref, handler, options, RegistrationSite{File: file, Line: line})
}

func registerActivity[In, Out any](
	registry *Registry,
	ref durableworkflow.ActivityRef[In, Out],
	handler func(context.Context, In) (Out, error),
	options ActivityRegistrationOptions,
	site RegistrationSite,
) error {
	if registry == nil {
		return errors.New("register activity requires a registry")
	}
	name := names.TrimWire(ref.Name())

	registry.mu.Lock()
	defer registry.mu.Unlock()

	if err := checkHandler[In]("activity", name, site, handler != nil); err != nil {
		return registry.reject(err)
	}

	names := registrationNames(name, options.Aliases)
	if err := checkNames("activity", names, site, func(candidate string) (RegistrationSite, bool) {
		entry, ok := registry.activities[candidate]
		return entry.site, ok
	}); err != nil {
		return registry.reject(err)
	}

	registered := bindHandler(site, handler)
	if registry.activities == nil {
		registry.activities = make(map[string]registeredHandler[context.Context])
	}
	for _, candidate := range names {
		registry.activities[candidate] = registered
	}
	return nil
}

func checkHandler[In any](kind, name string, site RegistrationSite, present bool) *RegistrationError {
	if reflect.TypeFor[In]().Kind() != reflect.Struct {
		return &RegistrationError{Kind: kind, Name: name, Site: site, reason: "input type must be a struct"}
	}
	if !present {
		return &RegistrationError{Kind: kind, Name: name, Site: site, reason: "handler is nil"}
	}
	return nil
}

func registrationNames(name string, aliases []string) []string {
	candidates := append([]string{name}, aliases...)
	for i := 1; i < len(candidates); i++ {
		candidates[i] = names.TrimWire(candidates[i])
	}
	return candidates
}

func checkNames(kind string, candidates []string, site RegistrationSite, existing func(string) (RegistrationSite, bool)) *RegistrationError {
	seen := make(map[string]struct{}, len(candidates))
	for _, candidate := range candidates {
		if !names.Valid(candidate) {
			return &RegistrationError{
				Kind: kind, Name: candidate, Site: site,
				reason: "an explicit UTF-8 wire name of 1 to 255 bytes is required",
			}
		}
		if original, ok := existing(candidate); ok {
			return &RegistrationError{Kind: kind, Name: candidate, Site: site, Original: &original}
		}
		if _, ok := seen[candidate]; ok {
			return &RegistrationError{Kind: kind, Name: candidate, Site: site, Original: &site}
		}
		seen[candidate] = struct{}{}
	}
	return nil
}

func (registry *Registry) reject(err *RegistrationError) error {
	if registry.firstError == nil {
		registry.firstError = err
	}
	return err
}

// ActivityTypes returns the sorted activity names to advertise on startup,
// including aliases. It returns the first registration error if any was refused.
func (registry *Registry) ActivityTypes() ([]string, error) {
	if registry == nil {
		return nil, errors.New("activity types require a registry")
	}
	registry.mu.RLock()
	defer registry.mu.RUnlock()

	if registry.firstError != nil {
		return nil, registry.firstError
	}
	return sortedNames(registry.activities), nil
}

// HandlerTypes gives the names a worker advertises, including aliases.
type HandlerTypes struct {
	Workflows  []string
	Activities []string
}

// HandlerTypes returns a sorted snapshot of the registry's workflow and
// activity names. It returns the first handler registration error.
func (registry *Registry) HandlerTypes() (HandlerTypes, error) {
	if registry == nil {
		return HandlerTypes{}, errors.New("handler types require a registry")
	}
	registry.mu.RLock()
	defer registry.mu.RUnlock()
	if registry.firstError != nil {
		return HandlerTypes{}, registry.firstError
	}
	return HandlerTypes{Workflows: sortedNames(registry.workflows), Activities: sortedNames(registry.activities)}, nil
}

func sortedNames[V any](entries map[string]V) []string {
	names := make([]string, 0, len(entries))
	for name := range entries {
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}
