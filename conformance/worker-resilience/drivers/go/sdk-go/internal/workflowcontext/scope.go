package workflowcontext

import "errors"

// RootScope is the implicit cancellation scope of a run. Run cancellation
// owns it.
const RootScope = "root"

type scopeKey struct{}

// Scope is a durable cancellation scope recorded in the run's history.
type Scope struct {
	ID       string
	Shielded bool
	Parent   *Scope
}

// ScopeRequest is the authored cancellation of a scope.
type ScopeRequest struct {
	// Reason is nil when no reason was given.
	Reason *string
	// CleanupTimeoutSeconds is zero for the Server's default.
	CleanupTimeoutSeconds int
}

// ScopeRuntime is the replay-owned cancellation scope surface.
type ScopeRuntime struct {
	// Open records or replays a scope opening under parent. A replay sets
	// shielded to what history records.
	Open func(parent string, shielded *bool, source Source) (string, error)
	// Request records or replays a scope cancellation request.
	Request func(scopeID string, request ScopeRequest, source Source) error
	// Enter names the scope of the operation about to run.
	Enter func(scopeID string)
}

// WithScopeRuntime provides the replay's scope runtime.
func WithScopeRuntime(ctx Context, runtime *ScopeRuntime) Context {
	ctx.scopes = runtime
	return ctx
}

// CurrentScope returns the innermost scope of a view, or nil at the root.
func CurrentScope(view ReadOnlyContext) *Scope {
	scope, _ := view.Value(scopeKey{}).(*Scope)
	return scope
}

// ScopeID returns the scope that operations started from ctx join.
func ScopeID(ctx Context) string {
	if scope := CurrentScope(ctx.view); scope != nil {
		return scope.ID
	}
	return RootScope
}

// OpenScope records a scope under the context's scope and returns a context
// whose operations join it.
func OpenScope(ctx Context, shielded bool, source Source) (Context, *Scope, error) {
	if ctx.scopes == nil || ctx.scopes.Open == nil {
		return ctx, nil, errors.New("cancellation scopes require an executing workflow")
	}
	ctx.observe()
	parent := CurrentScope(ctx.view)
	id, err := ctx.scopes.Open(ScopeID(ctx), &shielded, source)
	if err != nil {
		return ctx, nil, err
	}
	scope := &Scope{ID: id, Shielded: shielded, Parent: parent}
	ctx.view.values = &value{key: scopeKey{}, data: scope, parent: ctx.view.values}
	return ctx, scope, nil
}

// RequestScopeCancellation records the cancellation of scope.
func RequestScopeCancellation(ctx Context, scope *Scope, request ScopeRequest, source Source) error {
	if ctx.scopes == nil || ctx.scopes.Request == nil {
		return errors.New("cancelling a scope requires workflow or update handler code")
	}
	return ctx.scopes.Request(scope.ID, request, source)
}

func (ctx Context) enterScope() {
	if ctx.scopes != nil && ctx.scopes.Enter != nil {
		ctx.scopes.Enter(ScopeID(ctx))
	}
}
