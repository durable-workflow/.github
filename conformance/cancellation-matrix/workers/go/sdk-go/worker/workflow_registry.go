package worker

import (
	"context"
	"errors"
	"maps"
	"regexp"
	"runtime"

	"go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/internal/names"
	"go.durable-workflow.com/sdk/workflow"
)

var workflowRevisionPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)

type registeredWorkflow struct {
	main        registeredHandler[workflow.Context]
	fingerprint string
	signals     map[string]registeredHandler[workflow.Context]
	queries     map[string]registeredHandler[workflow.ReadOnlyContext]
	updates     map[string]registeredHandler[workflow.Context]
	validators  map[string]registeredHandler[workflow.ReadOnlyContext]
}

// RegisterWorkflow binds a workflow type to a handler.
// A workflow with a durableworkflow.Unit input also accepts an empty Avro argument list.
func RegisterWorkflow[In, Out any](
	registry *Registry,
	ref durableworkflow.WorkflowRef[In, Out],
	handler func(workflow.Context, In) (Out, error),
) error {
	_, file, line, _ := runtime.Caller(1)
	return registerWorkflow(registry, ref, handler, WorkflowRegistrationOptions{}, RegistrationSite{File: file, Line: line})
}

// WorkflowRegistrationOptions configures RegisterWorkflowWithOptions.
type WorkflowRegistrationOptions struct {
	// Aliases are additional wire names served by the same handler.
	Aliases []string
	// Revision opts in to an authored replay revision. Keep it when an
	// equivalent build moves or recompiles the workflow, and use a new one
	// after an intentional change to the definition's replay contract.
	// A revision is 1 to 128 ASCII letters, digits, dots, underscores, or
	// hyphens. Its first character must be a letter or digit. Empty means
	// no authored revision.
	Revision string
}

// RegisterWorkflowWithOptions binds a workflow type to a handler with
// aliases or an authored replay revision.
func RegisterWorkflowWithOptions[In, Out any](
	registry *Registry,
	ref durableworkflow.WorkflowRef[In, Out],
	handler func(workflow.Context, In) (Out, error),
	options WorkflowRegistrationOptions,
) error {
	_, file, line, _ := runtime.Caller(1)
	return registerWorkflow(registry, ref, handler, options, RegistrationSite{File: file, Line: line})
}

func registerWorkflow[In, Out any](
	registry *Registry,
	ref durableworkflow.WorkflowRef[In, Out],
	handler func(workflow.Context, In) (Out, error),
	options WorkflowRegistrationOptions,
	site RegistrationSite,
) error {
	if registry == nil {
		return errors.New("register workflow requires a registry")
	}
	registry.mu.Lock()
	defer registry.mu.Unlock()

	name := names.TrimWire(ref.Name())
	if err := checkHandler[In]("workflow", name, site, handler != nil); err != nil {
		return registry.reject(err)
	}
	var fingerprint string
	if revision := options.Revision; revision != "" {
		if !workflowRevisionPattern.MatchString(revision) {
			return registry.reject(&RegistrationError{
				Kind: "workflow", Name: name, Site: site, reason: "workflow revision must start with an ASCII letter or digit and contain 1 to 128 ASCII letters, digits, dots, underscores, or hyphens",
			})
		}
		fingerprint = "revision:v1:" + revision
	}
	names := registrationNames(name, options.Aliases)
	if err := checkNames("workflow", names, site, func(candidate string) (RegistrationSite, bool) {
		entry, ok := registry.workflows[candidate]
		if !ok {
			return RegistrationSite{}, false
		}
		return entry.main.site, true
	}); err != nil {
		return registry.reject(err)
	}

	entry := &registeredWorkflow{
		main:        bindHandler(site, handler),
		fingerprint: fingerprint,
		signals:     make(map[string]registeredHandler[workflow.Context]),
		queries:     make(map[string]registeredHandler[workflow.ReadOnlyContext]),
		updates:     make(map[string]registeredHandler[workflow.Context]),
		validators:  make(map[string]registeredHandler[workflow.ReadOnlyContext]),
	}
	if registry.workflows == nil {
		registry.workflows = make(map[string]*registeredWorkflow)
	}
	for _, candidate := range names {
		registry.workflows[candidate] = entry
	}
	return nil
}

// RegisterSignal binds a signal to a registered workflow. The handler runs
// before the workflow goes on, for each signal that arrived in the meantime, with
// workflow-scoped values. It cannot issue durable operations.
//
// An AwaitSignal that waits takes the signal itself, and the handler doesn't
// run. A signal that arrives while the workflow waits for something else, such
// as an activity, runs its handler and is also kept for an AwaitSignal that
// comes before the next condition.
func RegisterSignal[WI, WO, In any](registry *Registry, target durableworkflow.WorkflowRef[WI, WO], ref durableworkflow.SignalRef[In], handler func(workflow.Context, In) error) error {
	_, file, line, _ := runtime.Caller(1)
	var callback func(workflow.Context, In) (durableworkflow.Unit, error)
	if handler != nil {
		callback = func(ctx workflow.Context, in In) (durableworkflow.Unit, error) {
			return durableworkflow.Unit{}, handler(ctx, in)
		}
	}
	return registerCommand(registry, target.Name(), ref.Name(), "signal", RegistrationSite{File: file, Line: line}, callback,
		func(entry *registeredWorkflow) map[string]registeredHandler[workflow.Context] { return entry.signals })
}

// RegisterQuery binds a query to a registered workflow. Its read-only context
// exposes the frozen history clock.
func RegisterQuery[WI, WO, In, Out any](registry *Registry, target durableworkflow.WorkflowRef[WI, WO], ref durableworkflow.QueryRef[In, Out], handler func(workflow.ReadOnlyContext, In) (Out, error)) error {
	_, file, line, _ := runtime.Caller(1)
	return registerCommand(registry, target.Name(), ref.Name(), "query", RegistrationSite{File: file, Line: line}, handler,
		func(entry *registeredWorkflow) map[string]registeredHandler[workflow.ReadOnlyContext] {
			return entry.queries
		})
}

// RegisterUpdate binds a synchronous update to a registered workflow.
// The handler runs at a recorded durable wait and inherits the workflow's clock
// and values. Use those workflow-scoped values for state changes. A handler
// cannot issue durable operations. An error leaves no recorded application,
// so the next replay discards any in-memory changes from that attempt.
func RegisterUpdate[WI, WO, In, Out any](registry *Registry, target durableworkflow.WorkflowRef[WI, WO], ref durableworkflow.UpdateRef[In, Out], handler func(workflow.Context, In) (Out, error)) error {
	_, file, line, _ := runtime.Caller(1)
	return registerCommand(registry, target.Name(), ref.Name(), "update", RegistrationSite{File: file, Line: line}, handler,
		func(entry *registeredWorkflow) map[string]registeredHandler[workflow.Context] { return entry.updates })
}

// RegisterUpdateValidator binds a read-only validator to an update on a
// registered workflow. The update must also have a handler. The Server admits
// the update only after the validator returns nil.
func RegisterUpdateValidator[WI, WO, In, Out any](registry *Registry, target durableworkflow.WorkflowRef[WI, WO], ref durableworkflow.UpdateRef[In, Out], handler func(workflow.ReadOnlyContext, In) error) error {
	_, file, line, _ := runtime.Caller(1)
	var callback func(workflow.ReadOnlyContext, In) (durableworkflow.Unit, error)
	if handler != nil {
		callback = func(ctx workflow.ReadOnlyContext, in In) (durableworkflow.Unit, error) {
			return durableworkflow.Unit{}, handler(ctx, in)
		}
	}
	return registerCommand(registry, target.Name(), ref.Name(), "update validator", RegistrationSite{File: file, Line: line}, callback,
		func(entry *registeredWorkflow) map[string]registeredHandler[workflow.ReadOnlyContext] {
			return entry.validators
		})
}

func registerCommand[C, In, Out any](
	registry *Registry,
	workflowType, name, kind string,
	site RegistrationSite,
	handler func(C, In) (Out, error),
	handlers func(*registeredWorkflow) map[string]registeredHandler[C],
) error {
	if registry == nil {
		return errors.New("register workflow command requires a registry")
	}
	registry.mu.Lock()
	defer registry.mu.Unlock()

	name = names.TrimWire(name)
	entry, ok := registry.workflows[names.TrimWire(workflowType)]
	if !ok {
		return registry.reject(&RegistrationError{Kind: kind, Name: name, Site: site, reason: "target workflow is not registered"})
	}
	if err := checkHandler[In](kind, name, site, handler != nil); err != nil {
		return registry.reject(err)
	}
	if kind == "signal" && names.Reserved(name) {
		return registry.reject(&RegistrationError{Kind: kind, Name: name, Site: site, reason: "signal name is reserved by the workflow runtime"})
	}
	commands := handlers(entry)
	if err := checkNames(kind, []string{name}, site, func(candidate string) (RegistrationSite, bool) {
		previous, ok := commands[candidate]
		return previous.site, ok
	}); err != nil {
		return registry.reject(err)
	}
	commands[name] = bindHandler(site, handler)
	return nil
}

type commandContract struct {
	Signals          []string                   `json:"signals"`
	SignalContracts  []protectedCommandContract `json:"signal_contracts,omitempty"`
	Queries          []string                   `json:"queries"`
	QueryContracts   []protectedCommandContract `json:"query_contracts,omitempty"`
	Updates          []string                   `json:"updates"`
	UpdateContracts  []updateContract           `json:"update_contracts,omitempty"`
	UpdateValidators []string                   `json:"update_validators"`
}

type updateContract struct {
	Name       string            `json:"name"`
	Parameters []updateParameter `json:"parameters"`
}

type updateParameter struct {
	Name     string `json:"name"`
	Type     string `json:"type"`
	Required bool   `json:"required"`
}

type registryDeclaration struct {
	Activities             []string
	Workflows              []string
	Commands               map[string]commandContract
	ActivityHandlers       map[string]registeredHandler[context.Context]
	WorkflowHandlers       map[string]registeredHandler[workflow.Context]
	QueryHandlers          map[string]map[string]registeredHandler[workflow.ReadOnlyContext]
	SignalHandlers         map[string]map[string]registeredHandler[workflow.Context]
	UpdateHandlers         map[string]map[string]registeredHandler[workflow.Context]
	UpdateValidators       map[string]map[string]registeredHandler[workflow.ReadOnlyContext]
	DefinitionFingerprints map[string]string
}

func (registry *Registry) declaration() (registryDeclaration, error) {
	if registry == nil {
		return registryDeclaration{}, errors.New("worker registration requires a registry")
	}
	registry.mu.RLock()
	defer registry.mu.RUnlock()

	if registry.firstError != nil {
		return registryDeclaration{}, registry.firstError
	}
	declaration := registryDeclaration{
		Activities:             sortedNames(registry.activities),
		Workflows:              sortedNames(registry.workflows),
		Commands:               make(map[string]commandContract, len(registry.workflows)),
		ActivityHandlers:       maps.Clone(registry.activities),
		WorkflowHandlers:       make(map[string]registeredHandler[workflow.Context], len(registry.workflows)),
		QueryHandlers:          make(map[string]map[string]registeredHandler[workflow.ReadOnlyContext]),
		SignalHandlers:         make(map[string]map[string]registeredHandler[workflow.Context]),
		UpdateHandlers:         make(map[string]map[string]registeredHandler[workflow.Context]),
		UpdateValidators:       make(map[string]map[string]registeredHandler[workflow.ReadOnlyContext]),
		DefinitionFingerprints: make(map[string]string),
	}
	for name, entry := range registry.workflows {
		declaration.WorkflowHandlers[name] = entry.main
		if len(entry.signals) > 0 {
			declaration.SignalHandlers[name] = maps.Clone(entry.signals)
		}
		if len(entry.queries) > 0 {
			declaration.QueryHandlers[name] = maps.Clone(entry.queries)
		}
		if len(entry.updates) > 0 {
			declaration.UpdateHandlers[name] = maps.Clone(entry.updates)
		}
		validators := sortedNames(entry.validators)
		for _, validator := range validators {
			if _, exists := entry.updates[validator]; !exists {
				return registryDeclaration{}, &RegistrationError{Kind: "update validator", Name: validator,
					Site: entry.validators[validator].site, reason: "update handler is not registered"}
			}
		}
		if len(validators) > 0 {
			declaration.UpdateValidators[name] = maps.Clone(entry.validators)
		}
		if entry.fingerprint != "" {
			declaration.DefinitionFingerprints[name] = entry.fingerprint
		}
		commands := commandContract{
			Signals:          sortedNames(entry.signals),
			Queries:          sortedNames(entry.queries),
			Updates:          sortedNames(entry.updates),
			UpdateValidators: validators,
		}
		for _, update := range commands.Updates {
			// The Server's array contract admits the Avro map used for the
			// single Go struct. The worker validates the struct fields.
			commands.UpdateContracts = append(commands.UpdateContracts, updateContract{
				Name: update, Parameters: []updateParameter{{Name: "input", Type: "array", Required: true}},
			})
		}
		declaration.Commands[name] = commands
	}
	return declaration, nil
}
