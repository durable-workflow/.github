package client

import (
	"context"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"time"
)

// A mistyped workflow type, activity type or task queue looks like a slow run.
// A waiting client therefore asks the Server whether a worker can take the
// run's next task. All SDKs share the times and the texts.
const (
	firstResultPoll      = 50 * time.Millisecond
	longestResultPoll    = 500 * time.Millisecond
	missingWorkerRequest = 5 * time.Second
	mostNamedTypes       = 10
)

// resultPollDelay returns the delay after the given one. Delays are short at
// first, so that the result of a short run arrives when it ends.
func resultPollDelay(last time.Duration) time.Duration {
	if last == 0 {
		return firstResultPoll
	}
	return min(last*3/2, longestResultPoll)
}

type waitCheck struct {
	at   time.Duration
	warn bool
}

type waitingRun struct {
	client  *Client
	id      string
	path    string
	started time.Time
	checks  []waitCheck
	// missing says which worker the run waits for; empty if none is missing.
	missing string
}

func newWaitingRun(ctx context.Context, client *Client, id, path string) *waitingRun {
	run := &waitingRun{client: client, id: id, path: path, started: time.Now()}
	last := time.Duration(math.MaxInt64)
	if deadline, ok := ctx.Deadline(); ok {
		timeout := deadline.Sub(run.started)
		last = timeout - min(time.Second, timeout/5)
	}
	for _, at := range []time.Duration{5 * time.Second, 30 * time.Second} {
		if at < last {
			run.checks = append(run.checks, waitCheck{at: at, warn: true})
		}
	}
	if last < math.MaxInt64 {
		// The error at the caller's deadline carries this answer.
		run.checks = append(run.checks, waitCheck{at: last})
	}
	return run
}

// delay shortens a delay, so that the next check isn't late.
func (run *waitingRun) delay(next time.Duration) time.Duration {
	if len(run.checks) == 0 {
		return next
	}
	return max(0, min(next, run.checks[0].at-time.Since(run.started)))
}

func (run *waitingRun) check(ctx context.Context) {
	if len(run.checks) == 0 || time.Since(run.started) < run.checks[0].at {
		return
	}
	warn := run.checks[0].warn
	run.checks = run.checks[1:]
	run.missing = run.client.missingWorker(ctx, run.path)
	if warn && run.missing != "" {
		run.client.warnings.LogAttrs(ctx, slog.LevelWarn, fmt.Sprintf("workflow %q waits: %s", run.id, run.missing))
	}
}

type waitingRunDescription struct {
	WorkflowType string `json:"workflow_type"`
	TaskQueue    string `json:"task_queue"`
	WaitKind     string `json:"wait_kind"`
	WaitReason   string `json:"wait_reason"`
}

type waitingQueueDescription struct {
	Name    string `json:"name"`
	Pollers []struct {
		Status        string   `json:"status"`
		WorkflowTypes []string `json:"supported_workflow_types"`
		ActivityTypes []string `json:"supported_activity_types"`
	} `json:"pollers"`
	Stats struct {
		TypeCoverage struct {
			ByType []struct {
				TaskKind string `json:"task_kind"`
				Type     string `json:"type"`
				Reason   string `json:"reason"`
			} `json:"by_type"`
		} `json:"type_coverage"`
	} `json:"stats"`
}

// missingWorker is only a hint: it returns an empty text when it can't tell.
func (c *Client) missingWorker(ctx context.Context, path string) string {
	var run waitingRunDescription
	var queue waitingQueueDescription
	read := func(path string, output any) bool {
		ctx, cancel := context.WithTimeout(ctx, missingWorkerRequest)
		defer cancel()
		return c.request(ctx, "explain a waiting run", http.MethodGet, path, nil, output) == nil
	}
	if !read(path, &run) || run.TaskQueue == "" || !read("/api/task-queues/"+url.PathEscape(run.TaskQueue), &queue) {
		return ""
	}
	return describeMissingWorker(run, queue)
}

func describeMissingWorker(run waitingRunDescription, queue waitingQueueDescription) string {
	for _, entry := range queue.Stats.TypeCoverage.ByType {
		var waits bool
		switch entry.TaskKind {
		case "workflow":
			waits = run.WaitKind == "workflow-task" && entry.Type == run.WorkflowType
		case "activity":
			waits = slices.Contains(strings.Fields(run.WaitReason), entry.Type)
		}
		switch {
		case !waits:
		case entry.Reason == "no_active_pollers":
			return fmt.Sprintf("no worker polls the task queue %q yet", queue.Name)
		case entry.Reason == "unsupported_type":
			known, none := []string{}, "no workflows"
			for _, poller := range queue.Pollers {
				if poller.Status != "active" {
					continue
				}
				if entry.TaskKind == "workflow" {
					known = append(known, poller.WorkflowTypes...)
				} else {
					known = append(known, poller.ActivityTypes...)
				}
			}
			if entry.TaskKind == "activity" {
				none = "no activities"
			}
			return fmt.Sprintf("no worker on the task queue %q runs the %s type %q yet; its workers run %s",
				queue.Name, entry.TaskKind, entry.Type, nameTypes(known, none))
		}
	}
	return ""
}

func nameTypes(known []string, none string) string {
	slices.Sort(known)
	known = slices.Compact(known)
	if len(known) == 0 {
		return none
	}
	var names []string
	for _, name := range known[:min(len(known), mostNamedTypes)] {
		names = append(names, fmt.Sprintf("%q", name))
	}
	text := strings.Join(names, ", ")
	if more := len(known) - mostNamedTypes; more > 0 {
		text += fmt.Sprintf(" and %d more", more)
	}
	return text
}
