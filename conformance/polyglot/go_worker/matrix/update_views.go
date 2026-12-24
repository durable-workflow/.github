package main

import (
	"encoding/json"
	"errors"
	"fmt"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

// updateView is what an update's handler sees: the updates before it and the
// number of signals before it.
type updateView struct {
	Looks []string `json:"looks"`
	Notes int      `json:"notes"`
}

type lookRequest struct {
	ID      string      `json:"id"`
	Expects *updateView `json:"expects,omitempty"`
}

type updateViewsState struct {
	view     updateView
	finished bool
}

type updateViewsKey struct{}

func viewOf(ctx interface{ Value(any) any }) (*updateViewsState, error) {
	state, ok := ctx.Value(updateViewsKey{}).(*updateViewsState)
	if !ok {
		return nil, errors.New("the workflow has not started its wait")
	}
	return state, nil
}

func (s *updateViewsState) seen() updateView {
	return updateView{Looks: append([]string{}, s.view.Looks...), Notes: s.view.Notes}
}

func registerUpdateViews(registry *worker.Registry) error {
	views := dw.Workflow[requestInput, int]("polyglot.go.update-views")
	checked := dw.Update[lookRequest, updateView]("checked-look")
	look := func(ctx workflow.Context, request lookRequest) (updateView, error) {
		state, err := viewOf(ctx)
		if err != nil {
			return updateView{}, err
		}
		seen := state.seen()
		state.view.Looks = append(state.view.Looks, request.ID)
		return seen, nil
	}
	return errors.Join(
		worker.RegisterWorkflow(registry, views, func(ctx workflow.Context, _ requestInput) (int, error) {
			state := &updateViewsState{}
			ctx = workflow.WithValue(ctx, updateViewsKey{}, state)
			_, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "views-finish", Revision: "v1"},
				func() bool { return state.finished })
			return len(state.view.Looks), err
		}),
		worker.RegisterSignal(registry, views, dw.Signal[dw.Unit]("views-note"), func(ctx workflow.Context, _ dw.Unit) error {
			state, err := viewOf(ctx)
			if err == nil {
				state.view.Notes++
			}
			return err
		}),
		worker.RegisterSignal(registry, views, dw.Signal[dw.Unit]("views-finish"), func(ctx workflow.Context, _ dw.Unit) error {
			state, err := viewOf(ctx)
			if err == nil {
				state.finished = true
			}
			return err
		}),
		worker.RegisterUpdate(registry, views, dw.Update[lookRequest, updateView]("look"), look),
		worker.RegisterUpdate(registry, views, checked, look),
		worker.RegisterUpdateValidator(registry, views, checked, func(ctx workflow.ReadOnlyContext, request lookRequest) error {
			state, err := viewOf(ctx)
			if err != nil {
				return err
			}
			expected, _ := json.Marshal(request.Expects)
			seen, _ := json.Marshal(state.seen())
			if string(expected) != string(seen) {
				return fmt.Errorf("The validator sees %s.", seen)
			}
			return nil
		}),
		worker.RegisterQuery(registry, views, dw.Query[dw.Unit, updateView]("view"),
			func(ctx workflow.ReadOnlyContext, _ dw.Unit) (updateView, error) {
				state, err := viewOf(ctx)
				if err != nil {
					return updateView{}, err
				}
				return state.seen(), nil
			}),
	)
}
