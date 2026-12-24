package workflowcontext

import (
	"errors"
	"time"
)

// SelectMember is one prepared operation in a selection.
type SelectMember struct {
	Kind        string // activity, timer, child, signal, condition or group
	Name        string // activity type, child workflow type or signal name
	Arguments   string
	Activity    ActivityOptions
	Child       ChildWorkflowOptions
	Delay       time.Duration
	Condition   Condition
	Predicate   func() bool
	Group       []SelectMember // a group's child workflows
	Destination any
}

// Selection is a recorded winner.
type Selection struct {
	Winner  int
	Failure error
	// Satisfied is a winning condition's result.
	Satisfied bool
	Cancel    func(Source) error
}

type selectionRuntime func([]SelectMember, ReadOnlyContext, Source) (Selection, error)

func WithSelectionRuntime(ctx Context, run selectionRuntime) Context {
	ctx.selection = run
	return ctx
}

func Select(ctx Context, members []SelectMember, source Source) (Selection, error) {
	if ctx.selection == nil {
		return Selection{}, errors.New("workflow selection requires an executing workflow")
	}
	ctx.observe()
	return ctx.selection(members, ctx.view, source)
}
