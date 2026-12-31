package main

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"time"

	durableworkflow "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

// The workflow of ../../reports-v1.json: activities whose reports are large.

type reportStep struct {
	Number int    `json:"number"`
	Local  bool   `json:"local"`
	Step   string `json:"step"`
	Bytes  int    `json:"bytes"`
	Beats  int    `json:"beats"`
	Ticks  int    `json:"ticks"`
	Fails  bool   `json:"fails"`

	Within string `json:"within"`
	Calls  int    `json:"calls"`
	Takes  int    `json:"takes"`
	Text   string `json:"text"`

	Retry *reportRetry `json:"retry"`
}

type reportRetry struct {
	Attempts int      `json:"attempts"`
	Waits    []int    `json:"waits"`
	Final    []string `json:"final"`
}

type reportCase struct {
	Plan    []reportStep `json:"plan"`
	Waits   int          `json:"waits"`
	Returns int          `json:"returns"`
	Beside  int          `json:"beside"`
	Text    string       `json:"text"`
}

var (
	reports = durableworkflow.Workflow[reportCase, string]("matrix.reports")
	answer  = durableworkflow.Update[reportStep, string]("answer")
	told    = durableworkflow.Query[reportStep, string]("told")
	heavy   = durableworkflow.Activity[reportStep, string]("matrix.heavy")
)

func reportOnce(ctx context.Context, step reportStep) (string, error) {
	fmt.Println("report activity", step.Number)
	for range step.Beats {
		_ = worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{Details: json.RawMessage(`{"at":"` + strings.Repeat("x", 100_000) + `"}`)})
	}
	for at := range step.Ticks {
		if err := worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{Details: json.RawMessage(fmt.Sprintf(`{"at":%d}`, at))}); err != nil {
			return "", err
		}
	}
	if step.Fails {
		return "", &durableworkflow.ApplicationError{Type: "matrix.broken", Message: "it broke", NonRetryable: true}
	}
	return strings.Repeat("x", step.Bytes), nil
}

func runReports(ctx workflow.Context, input reportCase) (string, error) {
	if input.Waits > 0 {
		if err := workflow.Sleep(ctx, time.Duration(input.Waits)*time.Second); err != nil {
			return "", err
		}
	}
	if input.Beside > 0 {
		first, err := workflow.PrepareActivity(step, labelled{"first"})
		if err != nil {
			return "", err
		}
		if _, err := workflow.Select(ctx, first, workflow.PrepareTimer(time.Duration(input.Beside)*time.Second)); err != nil {
			return "", err
		}
	}
	for number, step := range input.Plan {
		step.Number, step.Text = number, strings.Repeat("x", step.Takes)
		if step.Step == "continue" {
			return "", workflow.ContinueAsNew(ctx, reportCase{Text: strings.Repeat("x", step.Bytes)})
		}
		if err := runReportStep(ctx, step); err != nil {
			fmt.Printf("report caught %d %.200s\n", number, err)
		}
	}
	return "done" + strings.Repeat("x", input.Returns), nil
}

func runReportStep(ctx workflow.Context, step reportStep) error {
	var err error
	large := strings.Repeat("x", step.Bytes)
	call := workflow.CallActivity[reportStep, string]
	if step.Local {
		call = workflow.CallLocalActivity[reportStep, string]
	}
	switch {
	case step.Step == "side_effect":
		_, err = workflow.SideEffect(ctx, func() (string, error) { return large, nil })
	case step.Step == "stream":
		err = workflow.AppendStream(ctx, "output", workflow.StreamItem{Payload: large})
	case step.Step == "timer":
		err = workflow.Sleep(ctx, 5*time.Second)
	case step.Step == "child":
		_, err = workflow.CallChildWorkflow(ctx, reports, reportCase{Text: large})
	case step.Within == "group":
		member := func(ctx workflow.Context) (string, error) { return workflow.CallLocalActivity(ctx, heavy, step) }
		members := slices.Repeat([]func(workflow.Context) (string, error){member}, max(step.Calls, 1))
		if step.Calls == 0 {
			members = append(members, func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, time.Second) })
		}
		_, err = workflow.Parallel(ctx, members...)
	case step.Within == "scope":
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := call(ctx, heavy, step)
			return err
		})
	case step.Retry != nil:
		policy := workflow.ActivityRetryPolicy{MaxAttempts: step.Retry.Attempts, NonRetryableErrorTypes: step.Retry.Final}
		for _, seconds := range step.Retry.Waits {
			policy.Backoff = append(policy.Backoff, time.Duration(seconds)*time.Second)
		}
		_, err = workflow.CallLocalActivityWithOptions(ctx, heavy, step, workflow.LocalActivityOptions{RetryPolicy: &policy})
	case step.Within == "policy":
		_, err = workflow.CallLocalActivityWithOptions(ctx, heavy, step, workflow.LocalActivityOptions{CancellationPolicy: workflow.ActivityCancellationWaitForStop})
	default:
		_, err = call(ctx, heavy, step)
	}
	return err
}

func answerLarge(_ workflow.Context, wanted reportStep) (string, error) {
	return strings.Repeat("x", wanted.Bytes), nil
}

func tellLarge(_ workflow.ReadOnlyContext, wanted reportStep) (string, error) {
	return strings.Repeat("x", wanted.Bytes), nil
}
