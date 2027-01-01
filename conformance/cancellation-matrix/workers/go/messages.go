package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	durableworkflow "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

// The interpreter of the programs of messages.py. message-programs.md describes them.

type (
	programInput struct {
		Program string `json:"program"`
	}
	number struct {
		Value int `json:"value"`
	}
	text struct {
		Text string `json:"text"`
	}
	programStep struct {
		Op      string        `json:"op"`
		Name    string        `json:"name"`
		Names   []string      `json:"names"`
		Seconds int           `json:"seconds"`
		Count   int           `json:"count"`
		Max     int           `json:"max"`
		MS      int           `json:"ms"`
		Steps   []programStep `json:"steps"`
	}
	program struct {
		ID      string           `json:"id"`
		Steps   []programStep    `json:"steps"`
		Totals  map[string]int   `json:"totals"`
		Read    map[string][]int `json:"read,omitempty"`
		Opens   int              `json:"opens"`
		Updates int              `json:"updates"`
		// scopes counts the open scopes: a Go scope holds no race and no group.
		scopes int
	}
	programKey struct{}
)

var (
	messages = durableworkflow.Workflow[programInput, string]("matrix.messages")
	declared = durableworkflow.Workflow[programInput, string]("matrix.messages.declared")
	report   = durableworkflow.Activity[text, string]("matrix.report")
	busy     = durableworkflow.Activity[number, string]("matrix.busy")
	beating  = durableworkflow.Activity[number, string]("matrix.beating")
	opens    = durableworkflow.Signal[number]("open")
	add      = durableworkflow.Update[number, int]("add")
)

// aloneInScope has the step that takes the place of a race or a group in a scope. "again" does nothing there.
var aloneInScope = map[string]string{
	"race": "again", "any": "again", "race_open": "condition", "race_update": "wait_update", "race_timer": "sleep",
	"race_activity": "activity", "group_activity": "activity", "group_timer": "sleep",
}

func (p *program) left(name string) int { return p.Totals[name] - len(p.Read[name]) }

func (p *program) opened(count int, seconds int) (workflow.ConditionOptions, func() bool) {
	return workflow.ConditionOptions{Key: fmt.Sprintf("opens-%d", count), Revision: "v1", Timeout: time.Duration(seconds) * time.Second}, func() bool { return p.Opens >= count }
}

func (p *program) updated(count int, seconds int) (workflow.ConditionOptions, func() bool) {
	return workflow.ConditionOptions{Key: fmt.Sprintf("updates-%d", count), Revision: "v1", Timeout: time.Duration(seconds) * time.Second}, func() bool { return p.Updates >= count }
}

func (p *program) wait(ctx workflow.Context, name string) error {
	value, err := workflow.AwaitSignal(ctx, durableworkflow.Signal[number](name))
	if err == nil {
		p.Read[name] = append(p.Read[name], value.Value)
	}
	return err
}

func (p *program) take(ctx workflow.Context, name string, most int) error {
	received, err := workflow.ReceiveMessages(ctx, durableworkflow.MessageStream[number](name), most)
	for _, message := range received {
		p.Read[name] = append(p.Read[name], message.Input.Value)
	}
	return err
}

func (p *program) race(ctx workflow.Context, names []string) error {
	first, err := workflow.PrepareSignal(durableworkflow.Signal[number](names[0]))
	if err != nil {
		return err
	}
	second, err := workflow.PrepareSignal(durableworkflow.Signal[number](names[1]))
	if err != nil {
		return err
	}
	won, err := workflow.Select(ctx, first, second)
	if err != nil {
		return err
	}
	value, err := []*workflow.Future[number]{first, second}[won.Index()].Get(ctx)
	if err == nil {
		p.Read[names[won.Index()]] = append(p.Read[names[won.Index()]], value.Value)
	}
	return err
}

// against races a condition or an activity with a timer.
func against(ctx workflow.Context, first workflow.Awaitable, err error, seconds int) error {
	if err == nil {
		_, err = workflow.Select(ctx, first, workflow.PrepareTimer(time.Duration(seconds)*time.Second))
	}
	return err
}

func (p *program) run(ctx workflow.Context, steps []programStep) error {
	for _, s := range steps {
		if err := p.follow(ctx, s); err != nil {
			return err
		}
	}
	return nil
}

func (p *program) follow(ctx workflow.Context, s programStep) error {
	var done *programStep
	// Panics if the worker drops the run while it waits here. No other run may notice.
	defer func() { _ = done.Op }()
	err := p.step(ctx, s)
	done = &s
	return err
}

func (p *program) step(ctx workflow.Context, s programStep) (err error) {
	sleep := func(ctx workflow.Context, seconds int) error {
		return workflow.Sleep(ctx, time.Duration(seconds)*time.Second)
	}
	call := func(ctx workflow.Context) (string, error) { return workflow.CallActivity(ctx, step, labelled{"step"}) }
	together := func(seconds int) error {
		_, err := workflow.Parallel(ctx, call, func(ctx workflow.Context) (string, error) { return "", sleep(ctx, seconds) })
		return err
	}
	inScope := func(options workflow.CancellationScopeOptions) error {
		p.scopes++
		defer func() { p.scopes-- }()
		return workflow.WithCancellationScope(ctx, options, func(ctx workflow.Context, _ *workflow.CancellationScope) error { return p.run(ctx, s.Steps) })
	}
	givenUp := func(body func(workflow.Context) error) error {
		err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
			if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "given up", CleanupTimeout: 600 * time.Second}); err != nil {
				return err
			}
			return body(ctx)
		})
		var cancelled *workflow.CancellationError
		if errors.As(err, &cancelled) && cancelled.ScopeID != "" {
			return nil
		}
		return err
	}
	if p.scopes > 0 {
		if alone, ok := aloneInScope[s.Op]; ok {
			s.Op = alone
		}
	}
	switch s.Op {
	case "wait":
		if p.left(s.Name) > 0 {
			return p.wait(ctx, s.Name)
		}
	case "race", "any":
		if p.left("a")+p.left("b") > 0 {
			return p.race(ctx, s.Names)
		}
	case "stream":
		if p.left(s.Name) > 0 {
			return p.take(ctx, s.Name, s.Max)
		}
	case "given_up":
		if p.left(s.Name) > 0 {
			return givenUp(func(ctx workflow.Context) error { return p.wait(ctx, s.Name) })
		}
	case "given_up_stream":
		if p.left(s.Name) > 0 {
			return givenUp(func(ctx workflow.Context) error { return p.take(ctx, s.Name, 1) })
		}
	case "block":
		time.Sleep(time.Duration(s.MS) * time.Millisecond)
	case "sleep":
		return sleep(ctx, s.Seconds)
	case "activity":
		_, err = call(ctx)
	case "beating":
		_, err = workflow.CallActivity(ctx, beating, number{s.MS})
	case "local":
		_, err = workflow.CallLocalActivity(ctx, busy, number{s.MS})
	case "side_effect":
		_, err = workflow.SideEffect(ctx, func() (int, error) { return 1, nil })
	case "condition":
		options, isTrue := p.opened(s.Count, s.Seconds)
		_, err = workflow.AwaitCondition(ctx, options, isTrue)
	case "wait_update", "group_update": // A Go group can't mix a condition with a timer, so the condition stands alone.
		options, isTrue := p.updated(s.Count, s.Seconds)
		_, err = workflow.AwaitCondition(ctx, options, isTrue)
	case "group_open":
		options, isTrue := p.opened(s.Count, s.Seconds)
		_, err = workflow.AwaitCondition(ctx, options, isTrue)
	case "race_open":
		condition, failed := workflow.PrepareCondition(p.opened(s.Count, 0))
		return against(ctx, condition, failed, s.Seconds)
	case "race_update":
		condition, failed := workflow.PrepareCondition(p.updated(s.Count, 0))
		return against(ctx, condition, failed, s.Seconds)
	case "race_timer":
		condition, failed := workflow.PrepareCondition(workflow.ConditionOptions{Key: "never", Revision: "v1"}, func() bool { return false })
		if failed != nil {
			return failed
		}
		won, err := workflow.Select(ctx, condition, workflow.PrepareTimer(time.Duration(s.Seconds)*time.Second))
		if err == nil && won.Index() == 0 {
			err = errors.New("a condition that's never true won the race")
		}
		return err
	case "race_activity":
		activity, failed := workflow.PrepareActivity(step, labelled{"race"})
		return against(ctx, activity, failed, 600)
	case "group_activity":
		return together(1)
	case "group_timer":
		return together(s.Seconds)
	case "scope":
		return inScope(workflow.CancellationScopeOptions{})
	case "shield":
		return inScope(workflow.CancellationScopeOptions{Shielded: true})
	case "timed", "again": // Go waits for a signal without a time limit. The top level continues as new.
	default:
		return fmt.Errorf("unknown step %s", s.Op)
	}
	return err
}

// rest reads what the steps left, and reports everything.
func (p *program) rest(ctx workflow.Context, cancelled bool) (string, error) {
	for _, name := range []string{"s", "t"} {
		for p.left(name) > 0 {
			if err := p.take(ctx, name, 2); err != nil {
				return "", err
			}
		}
	}
	for _, name := range []string{"b", "a"} {
		for p.left(name) > 0 {
			if err := p.wait(ctx, name); err != nil {
				return "", err
			}
		}
	}
	if !cancelled {
		options, isTrue := p.updated(p.Totals["updates"], 0)
		if _, err := workflow.AwaitCondition(ctx, options, isTrue); err != nil {
			return "", err
		}
	}
	read, err := json.Marshal(map[string]any{"a": p.Read["a"], "b": p.Read["b"], "s": p.Read["s"], "t": p.Read["t"], "updates": p.Updates})
	if err != nil {
		return "", err
	}
	_, err = workflow.CallActivity(ctx, report, text{string(read)})
	return string(read), err
}

func messagesFlow(ctx workflow.Context, input programInput) (string, error) {
	p := &program{}
	if err := json.Unmarshal([]byte(input.Program), p); err != nil {
		return "", err
	}
	if p.Read == nil {
		p.Read = map[string][]int{}
	}
	for _, name := range []string{"a", "b", "s", "t"} {
		if p.Read[name] == nil {
			p.Read[name] = []int{}
		}
	}
	ctx = workflow.WithValue(ctx, programKey{}, p)
	read, err := func() (string, error) {
		for i, s := range p.Steps {
			// Signals that a run took and nobody read end with it.
			if s.Op == "again" && p.left("a")+p.left("b") == 0 {
				p.Steps = p.Steps[i+1:]
				next, err := json.Marshal(p)
				if err != nil {
					return "", err
				}
				return "", workflow.ContinueAsNew(ctx, programInput{string(next)})
			}
			if err := p.follow(ctx, s); err != nil {
				return "", err
			}
		}
		return p.rest(ctx, false)
	}()
	var cancelled *workflow.CancellationError
	if !errors.As(err, &cancelled) {
		return read, err
	}
	if failed := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		_, err := p.rest(ctx, true)
		return err
	}); failed != nil {
		return "", failed
	}
	return "", err
}

func registerMessages(registry *worker.Registry) error {
	return errors.Join(
		worker.RegisterWorkflow(registry, declared, messagesFlow),
		worker.RegisterSignal(registry, declared, durableworkflow.Signal[number]("a"), nil),
		worker.RegisterSignal(registry, declared, durableworkflow.Signal[number]("b"), nil),
		worker.RegisterSignal(registry, declared, opens, func(ctx workflow.Context, _ number) error {
			ctx.Value(programKey{}).(*program).Opens++
			return nil
		}),
		worker.RegisterUpdate(registry, declared, add, func(ctx workflow.Context, value number) (int, error) {
			ctx.Value(programKey{}).(*program).Updates++
			return value.Value, nil
		}),
		worker.RegisterWorkflow(registry, messages, messagesFlow),
		worker.RegisterSignal(registry, messages, durableworkflow.Signal[number]("a"), nil),
		worker.RegisterSignal(registry, messages, durableworkflow.Signal[number]("b"), nil),
		worker.RegisterSignal(registry, messages, opens, func(ctx workflow.Context, _ number) error {
			ctx.Value(programKey{}).(*program).Opens++
			return nil
		}),
		worker.RegisterUpdate(registry, messages, add, func(ctx workflow.Context, value number) (int, error) {
			ctx.Value(programKey{}).(*program).Updates++
			return value.Value, nil
		}),
		worker.RegisterActivity(registry, report, func(_ context.Context, read text) (string, error) { return read.Text, nil }),
		worker.RegisterActivity(registry, beating, func(ctx context.Context, ms number) (string, error) {
			if err := worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{}); err != nil {
				return "", err
			}
			select {
			case <-ctx.Done():
				return "", context.Cause(ctx)
			case <-time.After(time.Duration(ms.Value) * time.Millisecond):
				return "beating", nil
			}
		}),
		worker.RegisterActivity(registry, busy, func(_ context.Context, ms number) (string, error) {
			time.Sleep(time.Duration(ms.Value) * time.Millisecond)
			return "", nil
		}),
	)
}
