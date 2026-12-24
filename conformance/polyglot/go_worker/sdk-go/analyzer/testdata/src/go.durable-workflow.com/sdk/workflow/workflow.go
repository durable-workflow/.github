package workflow

import (
	"time"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// Context and ReadOnlyContext are defined types, as in the v1 API.
type Context workflowcontext.Context
type ReadOnlyContext workflowcontext.ReadOnlyContext

func (Context) Now() time.Time { return time.Time{} }

type ConditionOptions struct{}
type ChildWorkflowOptions struct{}
type Future[T any] struct{}

type Awaitable interface{ awaitable() }

func (*Future[T]) awaitable() {}

func (*Future[T]) Get(Context) (T, error) {
	var zero T
	return zero, nil
}

type Selection struct{}

func All[T any](Context, ...*Future[T]) ([]T, error)  { return nil, nil }
func Select(Context, ...Awaitable) (Selection, error) { return Selection{}, nil }
func PrepareTimer(time.Duration) *Future[struct{}]    { return nil }
func PrepareSignal[T any](string) (*Future[T], error) { return nil, nil }
func Parallel[T any](Context, ...func(Context) (T, error)) ([]T, error) {
	return nil, nil
}
func CallChildWorkflowWithOptions(Context, string, ChildWorkflowOptions) (string, error) {
	return "", nil
}

func Sleep(Context, time.Duration) error { return nil }
func RandomInt64(Context) (int64, error) { return 0, nil }
func RandomUUID(Context) (string, error) { return "", nil }
func SideEffect[T any](_ Context, callback func() (T, error)) (T, error) {
	return callback()
}
func AwaitCondition(_ Context, _ ConditionOptions, predicate func() bool) (bool, error) {
	return predicate(), nil
}
