package main

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"strconv"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"

	durableworkflow "go.durable-workflow.com/sdk"
)

// The interpreter of the random programs: ../../random-programs.md has the format.

type randomStep struct {
	Op       string       `json:"op,omitempty"`
	ID       any          `json:"id,omitempty"`
	Steps    []randomStep `json:"steps,omitempty"`
	Name     string       `json:"name,omitempty"`
	Clean    []randomStep `json:"clean,omitempty"`
	Members  []randomStep `json:"members,omitempty"`
	Seconds  *float64     `json:"seconds,omitempty"`
	Signals  int          `json:"signals,omitempty"`
	Notes    int          `json:"notes,omitempty"`
	Sets     bool         `json:"sets,omitempty"` // when it has ended, the flag is set
	Flag     bool         `json:"flag,omitempty"` // it waits for the flag
	Policy   string       `json:"policy,omitempty"`
	Loser    string       `json:"loser,omitempty"`
	Keep     string       `json:"keep,omitempty"`
	Step     *randomStep  `json:"step,omitempty"`
	Ms       int          `json:"ms,omitempty"`
	Fails    int          `json:"fails,omitempty"`
	Final    bool         `json:"final,omitempty"` // no other attempt follows a failure
	Attempts int          `json:"attempts,omitempty"`
	Beats    int          `json:"heartbeat,omitempty"`
	Session  int          `json:"session,omitempty"` // the lease of its worker session, in seconds
	Sid      string       `json:"sid,omitempty"`     // the session's ID, if it isn't the run's
	TTL      int          `json:"ttl,omitempty"`     // how long the session lasts, in seconds
	Closes   bool         `json:"closes,omitempty"`  // it closes its session at its end
	Silent   bool         `json:"silent,omitempty"`
	Every    int          `json:"every,omitempty"`
	Limit    int          `json:"limit,omitempty"`   // the seconds of one attempt
	Backoff  int          `json:"backoff,omitempty"` // the seconds before each next one
	Within   any          `json:"within,omitempty"`  // an activity's seconds, or whether a scope's cleanup is in it
	OnCancel string       `json:"on_cancel,omitempty"`
	OnClose  string       `json:"on_close,omitempty"`
	Shield   bool         `json:"shield,omitempty"`
	Wrap     bool         `json:"wrap,omitempty"`
	Winner   bool         `json:"winner,omitempty"`
	Local    bool         `json:"local,omitempty"`
	Odd      string       `json:"odd,omitempty"`
	Seen     [][2]string  `json:"seen,omitempty"`
}

// A Go update takes a struct.
type whichScope struct {
	Scope any   `json:"scope"`
	With  []any `json:"with,omitempty"` // other scopes to cancel in the same update
}

type opened struct {
	run   string
	scope string
}

var (
	randomProgram = durableworkflow.Workflow[randomStep, [][2]string]("matrix.program")
	programWork   = durableworkflow.Activity[randomStep, string]("matrix.program.work")
	// The open scopes of each run, for the update.
	programScopes sync.Map
	blocked       sync.Map // the steps that have taken their time, by run
)

type programRun struct {
	seen      [][2]string // when, and what
	signals   int
	notes     int
	flag      bool
	cancelled bool // the run's cancellation has reached the workflow
	kept      map[string]func(workflow.Context) (string, error)
	left      map[string]workflow.Context // each scope's own
}

type programRunKey struct{}

func tell(what string, about map[string]any) {
	about["what"] = what
	text, _ := json.Marshal(about)
	fmt.Println("program", string(text))
}

// failed says that a step failed, and the program goes on after that. Any other error ends the workflow or suspends it.
func failed(err error) bool {
	var activity *durableworkflow.ActivityError
	var child *durableworkflow.ChildWorkflowError
	return errors.As(err, &activity) || errors.As(err, &child)
}

// whichFailed finds the step that failed in an error. Of a group, it's the member that failed first.
var whichFailed = regexp.MustCompile(`unlucky \d+|\d+ meant to fail`)

func stopped(err error) *workflow.CancellationError {
	var cancelled *workflow.CancellationError
	errors.As(err, &cancelled)
	return cancelled
}

func (step randomStep) activity() workflow.ActivityOptions {
	options := workflow.ActivityOptions{CancellationPolicy: workflow.ActivityCancellationPolicy(step.OnCancel), HeartbeatTimeout: time.Duration(step.Beats) * time.Second, StartToCloseTimeout: time.Duration(step.Limit) * time.Second}
	if step.Attempts > 0 {
		options.RetryPolicy = &workflow.ActivityRetryPolicy{MaxAttempts: step.Attempts, Backoff: []time.Duration{time.Second, 2 * time.Second}}
		if step.Backoff > 0 {
			options.RetryPolicy.Backoff = []time.Duration{time.Duration(step.Backoff) * time.Second}
		}
	}
	if within, err := strconv.Atoi(fmt.Sprint(step.Within)); err == nil {
		options.ScheduleToCloseTimeout = time.Duration(within) * time.Second
	}
	return options
}

// odd is what the text of an error has, and JSON or PostgreSQL can't hold: a part of an emoji, as after a text was cut, or a NUL.
func (step randomStep) odd() string {
	return map[string]string{"half": " \xf0\x9f", "nul": " \x00"}[step.Odd]
}

func (step randomStep) child() workflow.ChildWorkflowOptions {
	return workflow.ChildWorkflowOptions{CancellationPolicy: workflow.ChildCancellationPolicy(step.OnCancel), ParentClosePolicy: workflow.ParentClosePolicy(step.OnClose)}
}

func (step randomStep) condition(run *programRun) (workflow.ConditionOptions, func() bool) {
	if step.Flag {
		return workflow.ConditionOptions{Key: fmt.Sprint("flag-", step.ID), Revision: "v1"}, func() bool { return run.flag }
	}
	return workflow.ConditionOptions{Key: fmt.Sprint("signals-", step.ID), Revision: "v1"}, func() bool { return run.signals >= step.Signals && run.notes >= step.Notes }
}

func said[T any](value T, err error) (string, error) { return fmt.Sprint(value), err }

// see notes what the workflow saw, and when. A replay has to come to the same.
func (run *programRun) see(ctx workflow.Context, step randomStep, what string) error {
	now := ctx.Now().UTC().Format("2006-01-02T15:04:05.000000")
	if last := len(run.seen) - 1; last >= 0 && now < run.seen[last][0] {
		return fmt.Errorf("FAULT the clock went back from %s to %s", run.seen[last][0], now)
	}
	run.seen = append(run.seen, [2]string{now, fmt.Sprint(step.Op, " ", step.ID, " ", what)})
	return nil
}

// noted is an activity's argument. With what the workflow saw last, a replay that sees something else doesn't fit its history.
func (run *programRun) noted(step randomStep) randomStep {
	if step.Seen == nil {
		step.Seen = run.seen[max(0, len(run.seen)-1):]
	}
	return step
}

func (run *programRun) steps(ctx workflow.Context, steps []randomStep) error {
	for _, step := range steps {
		text, err := run.step(ctx, step)
		if failed(err) {
			text = "failed " + whichFailed.FindString(err.Error())
		} else if err != nil {
			return err
		} else if step.Sets {
			run.flag = true
		}
		if err := run.see(ctx, step, text); err != nil {
			return err
		}
	}
	return nil
}

// seconds is the time of a timer, or the limit of a condition that has one.
func (step randomStep) seconds() time.Duration {
	return time.Duration(*step.Seconds * float64(time.Second))
}

func (run *programRun) step(ctx workflow.Context, step randomStep) (string, error) {
	switch step.Op {
	case "activity":
		if step.Local {
			options := step.activity()
			return workflow.CallLocalActivityWithOptions(ctx, programWork, run.noted(step), workflow.LocalActivityOptions{
				HeartbeatTimeout: options.HeartbeatTimeout, RetryPolicy: options.RetryPolicy, CancellationPolicy: options.CancellationPolicy, StartToCloseTimeout: options.StartToCloseTimeout,
				ScheduleToCloseTimeout: options.ScheduleToCloseTimeout,
			})
		}
		options := step.activity()
		if step.Session > 0 {
			options.WorkerSession = &workflow.WorkerSessionOptions{ID: cmp.Or(step.Sid, ctx.RunID()), LeaseDuration: time.Duration(step.Session) * time.Second, TTL: time.Duration(step.TTL) * time.Second}
		}
		return workflow.CallActivityWithOptions(ctx, programWork, run.noted(step), options)
	case "child":
		return said(workflow.CallChildWorkflowWithOptions(ctx, randomProgram, step, step.child()))
	case "timer":
		return "fired", workflow.Sleep(ctx, step.seconds())
	case "signal":
		_, err := workflow.AwaitSignal(ctx, durableworkflow.Signal[empty](step.Name))
		return "came", err
	case "condition":
		options, isTrue := step.condition(run)
		if step.Seconds == nil {
			return "true", workflow.AwaitCondition(ctx, options, isTrue)
		}
		return said(workflow.AwaitConditionFor(ctx, step.seconds(), options, isTrue))
	case "group":
		branches := make([]func(workflow.Context) (string, error), len(step.Members))
		for i, member := range step.Members {
			branches[i] = func(ctx workflow.Context) (string, error) { return run.step(ctx, member) }
		}
		if step.Policy == "settle" {
			outcomes, err := workflow.ParallelSettled(ctx, branches...)
			return fmt.Sprint(len(outcomes)), err
		}
		return said(workflow.ParallelWithOptions(ctx, workflow.ParallelOptions{FailurePolicy: workflow.ParallelFailurePolicy(step.Policy)}, branches...))
	case "race":
		return run.race(ctx, step)
	case "prepare":
		_, run.kept[step.Keep] = run.future(*step.Step)
		return "prepared", nil
	case "join":
		text, err := run.kept[step.Keep](ctx)
		if errors.Is(err, workflow.ErrSelectionLost) {
			return "lost its race", nil
		}
		// The step was cancelled with its own scope, which the workflow has left, or with the run.
		if cancelled := stopped(err); cancelled != nil && ctx.Value(opened{}) == nil && (run.cancelled || !cancelled.RunCancelled) {
			return "cancelled", nil
		}
		return text, err
	case "through":
		// The workflow kept the scope, and uses it after it has left it.
		text, err := run.step(run.left[fmt.Sprint(step.ID)], *step.Step)
		if stopped(err) != nil {
			return "cancelled", nil
		}
		return text, err
	case "scope":
		return run.scope(ctx, step)
	case "shield":
		return "done", shielded(ctx, func(ctx workflow.Context) error { return run.steps(ctx, step.Steps) })
	case "caught":
		// The workflow takes the cancellation here, and goes on without a shield.
		if err := run.steps(ctx, step.Steps); err == nil {
			return "", errors.New("FAULT a call in a cancelled scope went on")
		} else if stopped(err) == nil {
			return "", err
		}
		return "caught", nil
	case "cancel":
		key := ctx.Value(opened{})
		if step.ID != nil {
			key = opened{key.(opened).run, fmt.Sprint(step.ID)}
		}
		found, _ := programScopes.Load(key)
		scope, ok := found.(*workflow.CancellationScope)
		if !ok {
			return "", errors.New("FAULT the code isn't in a scope")
		}
		return "asked", scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "inside", CleanupTimeout: 10 * time.Minute})
	case "effect":
		// Another value each time that it runs, so the workflow may see only the first one.
		return workflow.SideEffect(ctx, func() (string, error) {
			tell("effect", map[string]any{"run": ctx.RunID(), "id": step.ID})
			return fmt.Sprint(time.Now().UnixNano()), nil
		})
	case "block":
		// The workflow's code takes long, but only once. A replay is quick, so what ended meanwhile comes before the next step in the history.
		if _, done := blocked.LoadOrStore(opened{ctx.RunID(), fmt.Sprint(step.ID)}, true); !done {
			tell("block", map[string]any{"run": ctx.RunID(), "id": step.ID, "ms": step.Ms})
			time.Sleep(time.Duration(step.Ms) * time.Millisecond)
		}
		return "blocked", nil
	case "fail":
		return "", fmt.Errorf("%v meant to fail%s", step.ID, step.odd())
	}
	return "", errors.New("unknown step " + step.Op)
}

func shielded(ctx workflow.Context, body func(workflow.Context) error) error {
	return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error { return body(ctx) })
}

// future prepares a member of a race. The function reads its result.
func (run *programRun) future(step randomStep) (workflow.Awaitable, func(workflow.Context) (string, error)) {
	switch step.Op {
	case "activity":
		future := workflow.PrepareActivityWithOptions(programWork, run.noted(step), step.activity())
		return future, func(ctx workflow.Context) (string, error) { return future.Get(ctx) }
	case "signal":
		future := workflow.PrepareSignal(durableworkflow.Signal[empty](step.Name))
		return future, func(ctx workflow.Context) (string, error) { return said(future.Get(ctx)) }
	case "timer":
		future := workflow.PrepareTimer(step.seconds())
		return future, func(ctx workflow.Context) (string, error) { return said(future.Get(ctx)) }
	case "condition":
		options, isTrue := step.condition(run)
		if step.Seconds == nil {
			future := workflow.PrepareCondition(options, isTrue)
			return future, func(ctx workflow.Context) (string, error) { return said(future.Get(ctx)) }
		}
		future := workflow.PrepareConditionFor(step.seconds(), options, isTrue)
		return future, func(ctx workflow.Context) (string, error) { return said(future.Get(ctx)) }
	case "child":
		future := workflow.PrepareChildWorkflowWithOptions(randomProgram, step, step.child())
		return future, func(ctx workflow.Context) (string, error) { return said(future.Get(ctx)) }
	}
	children := make([]*workflow.Future[[][2]string], len(step.Members))
	for i, member := range step.Members {
		children[i] = workflow.PrepareChildWorkflowWithOptions(randomProgram, member, member.child())
	}
	future := workflow.PrepareChildGroup(children...)
	return future, func(ctx workflow.Context) (string, error) { return said(future.Get(ctx)) }
}

func (run *programRun) race(ctx workflow.Context, step randomStep) (string, error) {
	var members [2]workflow.Awaitable
	var results [2]func(workflow.Context) (string, error)
	for i := range members {
		members[i], results[i] = run.future(step.Members[i])
	}
	first, err := workflow.Select(ctx, members[:]...)
	if err != nil {
		return "", err
	}
	if err := run.see(ctx, step, fmt.Sprint("won by ", first.Index())); err != nil {
		return "", err
	}
	if step.Winner {
		again, err := results[first.Index()](ctx)
		if err != nil {
			return "", err
		}
		if err := run.see(ctx, step, "the winner again "+again); err != nil {
			return "", err
		}
	}
	if step.Keep != "" {
		run.kept[step.Keep] = results[1-first.Index()]
	}
	if step.Loser == "cancel" && step.Members[1-first.Index()].Op == "timer" {
		if err := first.CancelLosers(); err != nil {
			return "", err
		}
	}
	return results[first.Index()](ctx)
}

// clean runs a cleanup in a shield. A group or a race can't be in one, so the run's cancellation can interrupt them.
func (run *programRun) clean(ctx workflow.Context, steps []randomStep) error {
	body := func(ctx workflow.Context) error { return run.steps(ctx, steps) }
	for _, step := range steps {
		if step.Op == "group" || step.Op == "race" {
			already := run.cancelled
			err := body(ctx)
			if cancelled := stopped(err); cancelled != nil && (already || !cancelled.RunCancelled) {
				return errors.New("FAULT a cleanup was cancelled")
			}
			return err
		}
	}
	err := shielded(ctx, body)
	if stopped(err) != nil {
		return errors.New("FAULT a cleanup was cancelled")
	}
	return err
}

func (run *programRun) scope(ctx workflow.Context, step randomStep) (string, error) {
	key, before := opened{ctx.RunID(), fmt.Sprint(step.ID)}, run.cancelled
	err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: step.Shield}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		programScopes.Store(key, scope)
		run.left[key.scope] = ctx
		tell("opened", map[string]any{"run": key.run, "scope": step.ID, "name": whichScope{Scope: step.ID}})
		err := run.steps(workflow.WithValue(ctx, opened{}, key), step.Steps)
		if stopped(err) != nil {
			if err := run.see(ctx, step, "interrupted"); err != nil {
				return err
			}
			if step.Within == true {
				if err := run.clean(ctx, step.Clean); err != nil {
					return err
				}
			}
			if step.Wrap {
				err = fmt.Errorf("wrapped: %w", err)
			}
		}
		return err
	})
	cancelled := stopped(err)
	if err == nil || cancelled != nil {
		programScopes.Delete(key)
	}
	if cancelled == nil {
		return "left", err
	}
	run.cancelled = run.cancelled || cancelled.RunCancelled
	if step.Within != true {
		if err := run.clean(ctx, step.Clean); err != nil {
			return "", err
		}
	}
	// It can have come from further out. Then it goes on.
	if run.cancelled && !before {
		return "", err
	}
	return "cancelled", nil
}

func runProgram(ctx workflow.Context, program randomStep) ([][2]string, error) {
	run := &programRun{kept: map[string]func(workflow.Context) (string, error){}, left: map[string]workflow.Context{}}
	ctx = workflow.WithValue(ctx, programRunKey{}, run) // for the signal
	if err := run.see(ctx, randomStep{Op: "run"}, "started"); err != nil {
		return nil, err
	}
	err := run.steps(ctx, program.Steps)
	if cancelled := stopped(err); cancelled != nil {
		if !cancelled.RunCancelled {
			return nil, errors.New("FAULT the cancellation of a scope left it")
		}
		run.cancelled = true
		if err := run.see(ctx, randomStep{Op: "run"}, "interrupted"); err != nil {
			return nil, err
		}
		if err := run.clean(ctx, program.Clean); err != nil {
			return nil, err
		}
		if err := run.clean(ctx, []randomStep{{Op: "activity", ID: "cleaned", Seen: run.seen}}); err != nil {
			return nil, err
		}
	}
	return run.seen, err
}

func workOnce(ctx context.Context, step randomStep) (string, error) {
	info, _ := worker.ActivityInfoFromContext(ctx)
	say := func(what, how string) {
		tell(what, map[string]any{"run": info.RunID, "id": step.ID, "attempt": info.AttemptNumber, "call": info.AttemptID, "local": step.Local, "how": how})
	}
	say("start", "")
	how := "stopped"
	defer func() { say("end", how) }()
	for ends := time.Now().Add(time.Duration(step.Ms) * time.Millisecond); time.Until(ends) > 0; {
		if !step.Silent {
			if err := worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{}); err != nil {
				return "", err
			}
		}
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-time.After(min(time.Until(ends), time.Duration(cmp.Or(step.Every, 300))*time.Millisecond)):
		}
	}
	if info.AttemptNumber <= step.Fails {
		how = "failed"
		if step.Final {
			return "", &durableworkflow.ApplicationError{Type: "matrix.final", Message: fmt.Sprintf("unlucky %v", step.ID), NonRetryable: true}
		}
		return "", fmt.Errorf("unlucky %v%s", step.ID, step.odd())
	}
	how = "returned"
	if step.Closes {
		if err := worker.CloseWorkerSession(ctx); err != nil {
			return "", err
		}
	}
	return fmt.Sprint("did ", step.ID), nil
}

func registerPrograms(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, randomProgram, runProgram),
		worker.RegisterActivity(registry, programWork, workOnce),
		worker.RegisterSignal(registry, randomProgram, durableworkflow.Signal[empty]("one"), nil),
		worker.RegisterSignal(registry, randomProgram, durableworkflow.Signal[empty]("two"), nil),
		worker.RegisterSignal(registry, randomProgram, durableworkflow.Signal[empty]("go"), func(ctx workflow.Context, _ empty) error {
			ctx.Value(programRunKey{}).(*programRun).signals++
			return nil
		}),
		worker.RegisterUpdate(registry, randomProgram, durableworkflow.Update[empty, string]("note"), func(ctx workflow.Context, _ empty) (string, error) {
			ctx.Value(programRunKey{}).(*programRun).notes++
			return "noted", nil
		}),
		worker.RegisterUpdate(registry, randomProgram, durableworkflow.Update[whichScope, string]("cancel"), func(ctx workflow.Context, which whichScope) (string, error) {
			for _, id := range append([]any{which.Scope}, which.With...) {
				found, _ := programScopes.Load(opened{ctx.RunID(), fmt.Sprint(id)})
				scope, ok := found.(*workflow.CancellationScope)
				if !ok {
					return "", errors.New("no such scope is open")
				}
				if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "outside", CleanupTimeout: 10 * time.Minute}); err != nil {
					return "", err
				}
			}
			return "asked", nil
		}),
	)
}
