package main

import (
	"errors"
	"fmt"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The workflows of ../../losers-v1.json: one cancels the member that lost a race, and the other is the child in it.

type loserMember struct {
	Kind    string `json:"kind"`
	Seconds int    `json:"seconds"`
	Group   []int  `json:"group"`
}

type loserCase struct {
	Members []loserMember `json:"members"`
	By      string        `json:"by"`
	Pause   int           `json:"pause"`
}

type lateCase struct {
	Seconds int  `json:"seconds"`
	Fails   bool `json:"fails"`
}

var (
	losing = durableworkflow.Workflow[loserCase, string]("matrix.losers")
	late   = durableworkflow.Workflow[lateCase, string]("matrix.late")
	never  = durableworkflow.Signal[empty]("never")
)

func lateChild(ctx workflow.Context, input lateCase) (string, error) {
	if input.Seconds > 0 {
		if err := workflow.Sleep(ctx, time.Duration(input.Seconds)*time.Second); err != nil {
			return "", err
		}
	}
	if input.Fails {
		return "", errors.New("late")
	}
	return "late", nil
}

func raceMember(form loserMember) (workflow.Awaitable, error) {
	child := func(seconds int) (*workflow.Future[string], error) {
		return workflow.PrepareChildWorkflow(late, lateCase{max(seconds, -seconds), seconds < 0})
	}
	wait := time.Duration(form.Seconds) * time.Second
	switch form.Kind {
	case "group":
		var members []*workflow.Future[string]
		for _, seconds := range form.Group {
			member, err := child(seconds)
			if err != nil {
				return nil, err
			}
			members = append(members, member)
		}
		return workflow.PrepareChildGroup(members...)
	case "child":
		return child(form.Seconds)
	case "timer":
		return workflow.PrepareTimer(wait), nil
	case "signal":
		return workflow.PrepareSignal(never)
	}
	return workflow.PrepareCondition(workflow.ConditionOptions{Key: "never", Revision: "v1", Timeout: wait}, func() bool { return false })
}

func loser(ctx workflow.Context, input loserCase) (string, error) {
	var members []workflow.Awaitable
	for _, form := range input.Members {
		member, err := raceMember(form)
		if err != nil {
			return "", err
		}
		members = append(members, member)
	}
	race, err := workflow.Select(ctx, members...)
	if err != nil {
		return "", err
	}
	if err := workflow.Sleep(ctx, time.Duration(input.Pause)*time.Second); err != nil {
		return "", err
	}
	said := "taken"
	if err := race.CancelLosers(); err != nil {
		if input.By == "uncaught" {
			return "", err
		}
		fmt.Println("refused", err)
		said = "refused"
	}
	if err := workflow.Sleep(ctx, time.Second); err != nil {
		return "", err
	}
	if _, err := workflow.CallActivity(ctx, step, labelled{"after"}); err != nil {
		return "", err
	}
	return fmt.Sprint(race.Index(), " ", said), nil
}

func registerLosers(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, losing, loser),
		worker.RegisterSignal(registry, losing, never, func(workflow.Context, empty) error { return nil }),
		worker.RegisterWorkflow(registry, late, lateChild),
	)
}
