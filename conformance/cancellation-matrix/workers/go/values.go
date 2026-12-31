package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"

	durableworkflow "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

// The workflow of values.py: it sets one value, and then waits while the worker is replaced.

type (
	valueCase struct {
		Case string `json:"case"`
	}
	anyValue struct {
		Value any `json:"value"`
	}
	valueChild struct {
		Value any  `json:"value"`
		Fails bool `json:"fails"`
	}
	updatedKey struct{}
)

var (
	valued       = durableworkflow.Workflow[valueCase, string]("matrix.values")
	valuedChild  = durableworkflow.Workflow[valueChild, anyValue]("matrix.values.child")
	echoes       = durableworkflow.Activity[anyValue, anyValue]("matrix.echo")
	fails        = durableworkflow.Activity[anyValue, anyValue]("matrix.fail")
	failsTyped   = durableworkflow.Activity[anyValue, anyValue]("matrix.fail.typed")
	valueDone    = durableworkflow.Signal[anyValue]("done")
	valueTrace   = durableworkflow.Query[anyValue, []string]("trace")
	valueArrives = durableworkflow.Signal[anyValue]("value")
	valueTaken   = durableworkflow.Update[anyValue, any]("value")
	valueFails   = durableworkflow.Update[anyValue, any]("fail")
	valueStream  = durableworkflow.MessageStream[anyValue]("values")

	fitsMap      = durableworkflow.Signal[fitting[map[string]any]]("fits_map")
	fitsList     = durableworkflow.Signal[fitting[[]any]]("fits_list")
	fitsOptional = durableworkflow.Signal[fitting[*string]]("fits_optional")
	fitsFloat    = durableworkflow.Signal[fitting[float64]]("fits_float")
)

type fitting[T any] struct {
	Value T `json:"value"`
}

func awaitFitting[T any](ctx workflow.Context, signal durableworkflow.SignalRef[fitting[T]]) (any, error) {
	got, err := workflow.AwaitSignal(ctx, signal)
	return got.Value, err
}

func nested(kind string, levels int) (value any) {
	for range levels {
		if kind == "maps" {
			value = map[string]any{"k": value}
		} else {
			value = []any{value}
		}
	}
	return value
}

func depth(value any) (levels int) {
	for ; value != nil; levels++ {
		if entries, ok := value.(map[string]any); ok {
			value = entries["k"]
		} else {
			value = value.([]any)[0]
		}
	}
	return levels
}

func raise(message any) error {
	return &durableworkflow.ApplicationError{Type: "MatrixError", Message: fmt.Sprint(message)}
}

// seenError is what the workflow sees of a failed step.
func seenError(err error) (any, error) {
	var application *durableworkflow.ApplicationError
	if errors.As(err, &application) {
		return application.Message, nil
	}
	return nil, err
}

func registerValues(registry *worker.Registry) error {
	ignore := func(workflow.Context, anyValue) error { return nil }
	update := func(ctx workflow.Context, input anyValue) {
		updated := ctx.Value(updatedKey{}).(*[]any)
		*updated = append(*updated, input.Value)
	}
	return errors.Join(
		worker.RegisterWorkflow(registry, valued, runValue),
		worker.RegisterWorkflow(registry, valuedChild, func(_ workflow.Context, input valueChild) (anyValue, error) {
			if input.Fails {
				return anyValue{}, raise(input.Value)
			}
			return anyValue{input.Value}, nil
		}),
		worker.RegisterQuery(registry, valued, valueTrace, func(workflow.ReadOnlyContext, anyValue) ([]string, error) { return []string{"replayed"}, nil }),
		worker.RegisterSignal(registry, valued, valueDone, ignore),
		worker.RegisterSignal(registry, valued, fitsMap, nil),
		worker.RegisterSignal(registry, valued, fitsList, nil),
		worker.RegisterSignal(registry, valued, fitsOptional, nil),
		worker.RegisterSignal(registry, valued, fitsFloat, nil),
		worker.RegisterSignal(registry, valued, valueArrives, func(ctx workflow.Context, input anyValue) error { update(ctx, input); return nil }),
		worker.RegisterUpdate(registry, valued, valueTaken, func(ctx workflow.Context, input anyValue) (any, error) {
			update(ctx, input)
			return input.Value, nil
		}),
		worker.RegisterUpdate(registry, valued, valueFails, func(ctx workflow.Context, input anyValue) (any, error) {
			update(ctx, input)
			return nil, raise(input.Value)
		}),
		worker.RegisterActivity(registry, echoes, func(_ context.Context, input anyValue) (anyValue, error) { return input, nil }),
		worker.RegisterActivity(registry, failsTyped, func(_ context.Context, input anyValue) (anyValue, error) {
			return anyValue{}, &durableworkflow.ApplicationError{Type: fmt.Sprint(input.Value), Message: "it fails", NonRetryable: true}
		}),
		worker.RegisterActivity(registry, fails, func(_ context.Context, input anyValue) (anyValue, error) { return anyValue{}, raise(input.Value) }),
	)
}

func runValue(ctx workflow.Context, input valueCase) (string, error) {
	var given struct {
		Place  string `json:"place"`
		Value  any    `json:"value"`
		Nested string `json:"nested"`
		Levels int    `json:"levels"`
	}
	if err := json.Unmarshal([]byte(input.Case), &given); err != nil {
		return "", err
	}
	if given.Nested != "" {
		given.Value = nested(given.Nested, given.Levels)
	}
	updated := &[]any{}
	ctx = workflow.WithValue(ctx, updatedKey{}, updated)
	seen, err := setValue(ctx, given.Place, given.Value, updated)
	if err != nil {
		return "", err
	}
	if given.Nested != "" {
		seen = depth(seen)
	}
	result := map[string]any{"value": seen}
	if strings.HasPrefix(given.Place, "local_") {
		live, err := workflow.SideEffect(ctx, func() (anyValue, error) { return anyValue{seen}, nil })
		if err != nil {
			return "", err
		}
		result["live"] = live.Value
	}
	if err := workflow.Sleep(ctx, time.Second); err != nil {
		return "", err
	}
	if _, err := workflow.AwaitSignal(ctx, valueDone); err != nil {
		return "", err
	}
	if given.Place == "workflow_error" {
		return "", raise(given.Value)
	}
	text, err := json.Marshal(result)
	return string(text), err
}

func setValue(ctx workflow.Context, place string, value any, updated *[]any) (any, error) {
	text, _ := value.(string)
	once := workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1}}
	switch place {
	case "string":
		return nil, workflow.UpsertSearchAttributes(ctx, workflow.SearchAttributeString("MatrixText", text))
	case "keyword":
		return nil, workflow.UpsertSearchAttributes(ctx, workflow.SearchAttributeKeyword("MatrixKeyword", text))
	case "keywords":
		tags := []string{}
		for _, tag := range value.([]any) {
			tags = append(tags, tag.(string))
		}
		return nil, workflow.UpsertSearchAttributes(ctx, workflow.SearchAttributeKeywordList("MatrixTags", tags...))
	case "float":
		return nil, workflow.UpsertSearchAttributes(ctx, workflow.SearchAttributeFloat("MatrixRatio", value.(float64)))
	case "memo":
		return nil, workflow.UpsertMemo(ctx, map[string]any{"value": value})
	case "activity":
		got, err := workflow.CallActivity(ctx, echoes, anyValue{value})
		return got.Value, err
	case "local":
		got, err := workflow.CallLocalActivity(ctx, echoes, anyValue{value})
		return got.Value, err
	case "side_effect":
		got, err := workflow.SideEffect(ctx, func() (anyValue, error) { return anyValue{value}, nil })
		return got.Value, err
	case "child":
		got, err := workflow.CallChildWorkflow(ctx, valuedChild, valueChild{Value: value})
		return got.Value, err
	case "signal":
		got, err := workflow.AwaitSignal(ctx, valueArrives)
		return got.Value, err
	case "fits_map":
		return awaitFitting(ctx, fitsMap)
	case "fits_list":
		return awaitFitting(ctx, fitsList)
	case "fits_optional":
		return awaitFitting(ctx, fitsOptional)
	case "fits_float":
		return awaitFitting(ctx, fitsFloat)
	case "message":
		got, err := workflow.ReceiveMessage(ctx, valueStream)
		return got.Input.Value, err
	case "update", "update_error":
		_, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "value", Revision: "v1"}, func() bool { return len(*updated) > 0 })
		if err != nil {
			return nil, err
		}
		return (*updated)[0], nil
	case "activity_error":
		_, err := workflow.CallActivityWithOptions(ctx, fails, anyValue{value}, once)
		return seenError(err)
	case "local_error":
		_, err := workflow.CallLocalActivity(ctx, fails, anyValue{value})
		return seenError(err)
	case "clock":
		if _, err := workflow.CallActivity(ctx, echoes, anyValue{"first"}); err != nil {
			return nil, err
		}
		before := ctx.Now()
		options := workflow.ConditionOptions{Key: "go", Revision: "v1", Timeout: time.Duration(value.(float64)) * time.Second}
		met, err := workflow.AwaitCondition(ctx, options, func() bool { return slices.Contains(*updated, "go") })
		if err != nil {
			return nil, err
		}
		read := []any{before.Format(time.RFC3339Nano), ctx.Now().Format(time.RFC3339Nano), met}
		first, err := workflow.SideEffect(ctx, func() (anyValue, error) { return anyValue{read}, nil })
		return []any{first.Value, read}, err
	case "local_type":
		_, err := workflow.CallLocalActivity(ctx, failsTyped, anyValue{value})
		var application *durableworkflow.ApplicationError
		if errors.As(err, &application) {
			return application.Type, nil
		}
		return nil, err
	case "child_error":
		_, err := workflow.CallChildWorkflow(ctx, valuedChild, valueChild{Value: value, Fails: true})
		return seenError(err)
	case "race":
		return raceOf(ctx, value.(map[string]any), updated)
	case "scope_reason":
		err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
			if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: text}); err != nil {
				return err
			}
			return workflow.Sleep(ctx, 10*time.Minute)
		})
		var cancelled *workflow.CancellationError
		if errors.As(err, &cancelled) && cancelled.ScopeID != "" {
			return cancelled.Reason, nil
		}
		return nil, err
	case "ending":
		given := value.(map[string]any)
		return nil, ended(ctx, given["where"].(string), given["how"].(string), given)
	case "cancel_reason":
		_, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "never", Revision: "v1"}, func() bool { return false })
		if _, cleanup := workflow.CallActivity(ctx, echoes, anyValue{"cleanup"}); cleanup != nil {
			return nil, cleanup
		}
		return nil, err
	}
	return nil, nil
}

// raceOf returns what the second member of a race gives while the first one is still open.
func raceOf(ctx workflow.Context, given map[string]any, updated *[]any) (any, error) {
	condition, err := workflow.PrepareCondition(workflow.ConditionOptions{Key: "go", Revision: "v1"}, func() bool { return slices.Contains(*updated, "go") })
	if err != nil {
		return nil, err
	}
	children := func(queue string, results ...any) (*workflow.Future[[]anyValue], error) {
		var futures []*workflow.Future[anyValue]
		for _, result := range results {
			future, err := workflow.PrepareChildWorkflowWithOptions(valuedChild, valueChild{Value: result}, workflow.ChildWorkflowOptions{TaskQueue: queue})
			if err != nil {
				return nil, err
			}
			futures = append(futures, future)
		}
		return workflow.PrepareChildGroup(futures...)
	}
	if given["open"] == "group" {
		group, err := children("matrix-nowhere", "late", "late")
		if err != nil {
			return nil, err
		}
		if _, err := workflow.Select(ctx, group, condition); err != nil {
			return nil, err
		}
		return condition.Get(ctx)
	}
	group, err := children("", given["wins"].([]any)...)
	if err != nil {
		return nil, err
	}
	var open workflow.Awaitable = condition
	if given["open"] == "timer" {
		open = workflow.PrepareTimer(10 * time.Minute)
	}
	if _, err := workflow.Select(ctx, open, group); err != nil {
		return nil, err
	}
	seen := []any{}
	won, err := group.Get(ctx)
	for _, result := range won {
		seen = append(seen, result.Value)
	}
	return seen, err
}

// ended waits where the case says until the run is cancelled or its time is over, cleans up and ends as the case says.
func ended(ctx workflow.Context, where, how string, given map[string]any) error {
	long := 10 * time.Minute
	var err error
	switch where {
	case "root":
		err = workflow.Sleep(ctx, long)
	case "scope":
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			return workflow.Sleep(ctx, long)
		})
	case "own_scope":
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
			if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "too slow"}); err != nil {
				return err
			}
			return workflow.Sleep(ctx, long)
		})
	case "child":
		text, failed := json.Marshal(map[string]any{"place": "ending", "value": map[string]any{"where": "scope", "how": how, "by": given["by"]}})
		if failed != nil {
			return failed
		}
		_, err = workflow.CallChildWorkflowWithOptions(ctx, valued, valueCase{string(text)}, workflow.ChildWorkflowOptions{CancellationPolicy: workflow.ChildCancellationWaitForCompletion})
		return err
	}
	cleanup := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		if how == "too_late" {
			return workflow.Sleep(ctx, long)
		}
		pause := time.Second
		if where == "own_scope" {
			pause = 6 * time.Second // the run is cancelled meanwhile
		}
		if err := workflow.Sleep(ctx, pause); err != nil || how != "gives_up" {
			return err
		}
		if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "the refund takes too long"}); err != nil {
			return err
		}
		return workflow.Sleep(ctx, long)
	})
	if where == "own_scope" && cleanup == nil {
		var cancelled *workflow.CancellationError
		if failed := workflow.Sleep(ctx, long); !errors.As(failed, &cancelled) { // here the run's cancellation arrives
			return failed
		}
	}
	switch {
	case cleanup != nil:
		return cleanup
	case how == "throws":
		return raise("the refund failed")
	case how == "wraps":
		return fmt.Errorf("the order was withdrawn: %w", err)
	}
	return err
}
