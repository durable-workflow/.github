// The Go worker of the cancellation matrix, for the cases of exits.py and races-v1.json. See README.md.
package main

import (
	"cmp"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"os"
	"os/signal"
	"strconv"
	"sync"
	"syscall"
	"time"

	durableworkflow "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

type exitCase struct {
	Place   string `json:"place"`
	Leaves  string `json:"leaves"`
	Catches string `json:"catches"`
	Cleans  string `json:"cleans"`
	Ends    string `json:"ends"`
	Records bool   `json:"records"`
	Step    string `json:"step"`
	Settles bool   `json:"settles"`
}

type empty struct{}

type labelled struct {
	Label string `json:"label"`
}

var (
	exit    = durableworkflow.Workflow[exitCase, string]("matrix.exit")
	child   = durableworkflow.Workflow[empty, string]("matrix.child")
	step    = durableworkflow.Activity[labelled, string]("matrix.step")
	cleanup = durableworkflow.Activity[labelled, string]("matrix.cleanup")
	open    = durableworkflow.Signal[empty]("go")
	stop    = durableworkflow.Update[labelled, string]("cancel")
	giveIn  = durableworkflow.Update[labelled, string]("give_up")
	trace   = durableworkflow.Query[empty, []string]("trace")
)

// The outermost scope of each run, for the update handler: its context knows only the innermost one.
var scopes sync.Map

func wait(ctx workflow.Context, input exitCase) error {
	long := 600 * time.Second
	if input.Settles {
		long = 8 * time.Second
	}
	options := workflow.ActivityOptions{StartToCloseTimeout: 5 * time.Minute}
	call := func(label string) func(workflow.Context) (string, error) {
		return func(ctx workflow.Context) (string, error) {
			return workflow.CallActivityWithOptions(ctx, step, labelled{label}, options)
		}
	}
	switch input.Step {
	case "activity":
		_, err := call("step")(ctx)
		return err
	case "timer":
		return workflow.Sleep(ctx, long)
	case "child":
		_, err := workflow.CallChildWorkflow(ctx, child, empty{})
		return err
	case "condition":
		// Without a signal handler, the signal itself is what the workflow waits for.
		_, err := workflow.AwaitSignal(ctx, open)
		return err
	case "group":
		_, err := workflow.Parallel(ctx, call("member"), func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, long) })
		return err
	case "selection":
		work, err := workflow.PrepareActivityWithOptions(step, labelled{"member"}, options)
		if err != nil {
			return err
		}
		_, err = workflow.Select(ctx, work, workflow.PrepareTimer(600*time.Second))
		return err
	}
	return errors.New("no step " + input.Step)
}

func run(ctx workflow.Context, input exitCase) (string, error) {
	outermost := ""
	// The innermost scope: what the case does with the cancellation before it leaves.
	inside := func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		if outermost == "" {
			outermost = scope.ID()
			scopes.Store(ctx.RunID(), scope)
		}
		err := wait(ctx, input)
		var cancelled *workflow.CancellationError
		if !errors.As(err, &cancelled) {
			return err
		}
		if input.Records {
			if _, err := workflow.SideEffect(ctx, func() (string, error) { return "leaving", nil }); err != nil {
				return err
			}
		}
		switch input.Leaves {
		case "handled":
			return nil
		case "wrapped":
			return fmt.Errorf("wrapped: %w", err)
		case "replaced":
			return errors.New("replaced")
		}
		return err
	}
	body := inside
	if input.Place == "inner" {
		body = func(ctx workflow.Context, scope *workflow.CancellationScope) error {
			outermost = scope.ID()
			scopes.Store(ctx.RunID(), scope)
			err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, inside)
			var cancelled *workflow.CancellationError
			if input.Leaves == "handled_outside" && errors.As(err, &cancelled) {
				return nil
			}
			return err
		}
	}
	plain := func(label string) error { _, err := workflow.CallActivity(ctx, step, labelled{label}); return err }
	main := func() error {
		var err error
		if input.Place == "root" {
			err = wait(ctx, input)
		} else {
			err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, body)
		}
		if err != nil {
			return err
		}
		// The scope returned, so the run's cancellation arrives here.
		return plain("after")
	}
	clean := func(label string) error {
		_, err := workflow.CallActivityWithOptions(ctx, cleanup, labelled{label}, workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 5}})
		return err
	}

	if err := plain("lead"); err != nil {
		return "", err
	}
	if input.Cleans == "saga" {
		var saga workflow.Saga
		saga.AddCompensation("1", func(workflow.Context) error { return clean("1") })
		saga.AddCompensation("2", func(workflow.Context) error { return clean("2") })
		if err := main(); err != nil {
			return "", saga.Compensate(ctx, err)
		}
		return "after", nil
	}
	err := main()
	if err == nil {
		return "after", nil
	}
	kind := kindOf(err)
	if kind == "" { // the worker suspends the workflow with an error of its own
		return "", err
	}
	var cancelled *workflow.CancellationError
	named := errors.As(err, &cancelled)
	if !(input.Catches == "any" || input.Catches == "type" && named || input.Catches == "scope_id" && named && cancelled.ScopeID == outermost) {
		return "", err
	}
	fmt.Println("caught:" + kind)
	if input.Cleans != "nothing" {
		failed := clean("1")
		if input.Cleans == "again" && errors.As(failed, &cancelled) {
			failed = clean("1")
		}
		if failed == nil {
			failed = clean("2")
		}
		if failed != nil {
			return "", failed
		}
	}
	switch input.Ends {
	case "returns":
		return "returned", nil
	case "wrapped":
		return "", fmt.Errorf("wrapped: %w", err)
	case "replaced":
		return "", errors.New("replaced")
	}
	return "", err
}

func kindOf(err error) string {
	var cancelled *workflow.CancellationError
	switch {
	case err.Error() == "replaced":
		return "replaced"
	case !errors.As(err, &cancelled):
		return ""
	case error(cancelled) != err:
		return "wrapped"
	case cancelled.ScopeID == "":
		return "run"
	}
	return "scope"
}

type raceCase struct {
	Race    string `json:"race"`
	Wait    string `json:"wait"`
	Cleanup string `json:"cleanup"`
	// Parent asks for a parent of the case, whose child gets this ID.
	Parent string `json:"parent"`
	Ends   string `json:"ends"`
	// Count is the number of local activities of the race "locals", two if it's missing. After the one with the number
	// Pause, the workflow waits for a timer.
	Count int `json:"count"`
	Pause int `json:"pause"`
	// Attempts limits the activity whose result no payload can hold.
	Attempts int `json:"attempts"`
	// Label is what the activity of the race "work" prints.
	Label string `json:"label"`
	// Reads says that it reads a message before and after the race, or only the last one.
	Reads string `json:"reads"`
}

var (
	raced  = durableworkflow.Workflow[raceCase, string]("matrix.race")
	arrive = durableworkflow.Signal[empty]("arrive")
	other  = durableworkflow.Signal[empty]("other")
	local  = durableworkflow.Activity[labelled, string]("matrix.held")
	odd    = durableworkflow.Activity[labelled, uint64]("matrix.odd")
	work   = durableworkflow.Activity[labelled, string]("matrix.work")
	quick  = durableworkflow.Activity[labelled, string]("matrix.local")
	refuse = durableworkflow.Activity[labelled, string]("matrix.refuse")
	// refusing is a child workflow that fails.
	refusing = durableworkflow.Workflow[empty, string]("matrix.refusing")
)

type wentKey struct{}

// giveUp opens a scope and cancels it before a long wait in it, late after a condition that is true from the start.
func giveUp(ctx workflow.Context, late bool) error {
	return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		if late {
			if _, err := workflow.AwaitCondition(ctx, workflow.ConditionOptions{Key: "late", Revision: "v1"}, func() bool { return true }); err != nil {
				return handled(err)
			}
		}
		if err := scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "too slow"}); err != nil {
			return err
		}
		if err := workflow.Sleep(ctx, 600*time.Second); err != nil {
			return handled(err)
		}
		return errors.New("the wait in a cancelled scope wasn't interrupted")
	})
}

// handled takes the cancellation of the scope around the code. The run's own arrives at the next step outside.
func handled(err error) error {
	var cancelled *workflow.CancellationError
	if errors.As(err, &cancelled) && cancelled.ScopeID != "" {
		return nil
	}
	return err
}

// tidy is the step that a cleanup takes before its activity.
func tidy(ctx workflow.Context, kind string, isOpen func(string) (workflow.ConditionOptions, func() bool)) error {
	call := func(ctx workflow.Context) (string, error) { return workflow.CallActivity(ctx, step, labelled{"tidy"}) }
	quickly := func(ctx workflow.Context) (string, error) {
		return workflow.CallLocalActivity(ctx, quick, labelled{"tidy"})
	}
	begin := func(ctx workflow.Context) (string, error) { return workflow.CallChildWorkflow(ctx, child, empty{}) }
	switch kind {
	case "nothing", "returns":
		return nil
	case "child_refused":
		_, err := workflow.CallChildWorkflow(ctx, refusing, empty{})
		return err
	case "activity":
		_, err := call(ctx)
		return err
	case "local_activity":
		_, err := quickly(ctx)
		return err
	case "local_group":
		_, err := workflow.Parallel(ctx, quickly, quickly)
		return err
	case "timer":
		return workflow.Sleep(ctx, time.Second)
	case "side_effect":
		_, err := workflow.SideEffect(ctx, func() (string, error) { return "tidy", nil })
		return err
	case "version":
		_, err := workflow.GetVersion(ctx, "tidy", 1, 1)
		return err
	case "memo":
		return workflow.UpsertMemo(ctx, map[string]any{"matrix": "tidy"})
	case "selection_timer":
		work, err := workflow.PrepareActivityWithOptions(step, labelled{"tidy"}, workflow.ActivityOptions{TaskQueue: "nobody"})
		if err != nil {
			return err
		}
		_, err = workflow.Select(ctx, work, workflow.PrepareTimer(time.Second))
		return err
	case "children":
		_, err := workflow.Parallel(ctx, begin, begin)
		return err
	case "signal_wait":
		_, err := workflow.AwaitSignal(ctx, arrive)
		return err
	case "external_signal":
		// Nobody has this ID. History shows that the Server got the signal.
		_ = workflow.SignalExternalWorkflow(ctx, "nobody", "", arrive, empty{})
		return nil
	case "service_call":
		_, _ = workflow.CallServiceOperation(ctx, durableworkflow.ServiceOperation[empty, string]("nowhere", "matrix", "tidy"), empty{}, workflow.ServiceOperationOptions{})
		return nil
	case "scope_child":
		return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := begin(ctx)
			return err
		})
	case "group":
		_, err := workflow.Parallel(ctx, call, func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, 3*time.Second) })
		return err
	case "selection":
		work, err := workflow.PrepareActivity(step, labelled{"tidy"})
		if err != nil {
			return err
		}
		_, err = workflow.Select(ctx, work, workflow.PrepareTimer(600*time.Second))
		return err
	case "child":
		_, err := workflow.CallChildWorkflow(ctx, child, empty{})
		return err
	case "scope":
		return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := call(ctx)
			return err
		})
	case "condition":
		options, predicate := isOpen("tidy")
		_, err := workflow.AwaitCondition(ctx, options, predicate)
		return err
	case "limit":
		options := workflow.ConditionOptions{Key: "tidy", Revision: "v1", Timeout: 6 * time.Second}
		met, err := workflow.AwaitCondition(ctx, options, func() bool { return false })
		if met {
			return errors.New("a condition that is false was met")
		}
		return err
	}
	if kind == "refused" {
		_, err := workflow.CallActivityWithOptions(ctx, refuse, labelled{"tidy"}, workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1}})
		return err
	}
	if kind == "give_up" {
		return giveUp(ctx, false)
	}
	return errors.New("no cleanup " + kind)
}

// interrupted waits as the case says, and takes one more step if nothing interrupts it.
func interrupted(ctx workflow.Context, input raceCase, isOpen func(string) (workflow.ConditionOptions, func() bool)) (string, error) {
	held := func(ctx workflow.Context) (string, error) {
		return workflow.CallActivityWithOptions(ctx, step, labelled{"held"}, workflow.ActivityOptions{StartToCloseTimeout: 5 * time.Minute})
	}
	long := func(ctx workflow.Context) (string, error) { return "", workflow.Sleep(ctx, 600*time.Second) }
	read := func() (string, error) {
		messages, err := workflow.ReceiveMessages(ctx, durableworkflow.MessageStream[labelled]("inbox"), 1)
		if err != nil {
			return "", err
		}
		return messages[0].Input.Label, nil
	}
	if input.Reads != "" {
		if label, err := read(); err != nil || input.Reads == "last" {
			return label, err
		}
	}
	var err error
	switch input.Race + input.Wait {
	case "timer":
		_, err = long(ctx)
	case "activity":
		_, err = held(ctx)
	case "group":
		_, err = workflow.Parallel(ctx, held, long)
	case "in_scope", "in_scope_plain":
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := long(ctx)
			return err
		})
	case "scope", "scopes":
		err = workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := long(ctx)
			return handled(err)
		})
		if err == nil && input.Wait == "scopes" {
			err = giveUp(ctx, true)
		}
	case "race":
		condition, failed := workflow.PrepareCondition(isOpen("go"))
		if failed != nil {
			return "", failed
		}
		_, err = workflow.Select(ctx, workflow.PrepareTimer(600*time.Second), condition)
	case "condition":
		if input.Wait != "" {
			options, predicate := isOpen("go")
			_, err = workflow.AwaitCondition(ctx, options, predicate)
			break
		}
		condition, failed := workflow.PrepareCondition(isOpen("go"))
		if failed != nil {
			return "", failed
		}
		_, err = workflow.Select(ctx, workflow.PrepareTimer(600*time.Second), condition)
	case "signal":
		if input.Wait != "" {
			_, err = workflow.AwaitSignal(ctx, arrive)
			break
		}
		first, failed := workflow.PrepareSignal(arrive)
		if failed != nil {
			return "", failed
		}
		second, failed := workflow.PrepareSignal(other)
		if failed != nil {
			return "", failed
		}
		_, err = workflow.Select(ctx, first, second)
	case "child":
		if input.Wait != "" {
			_, err = workflow.CallChildWorkflow(ctx, child, empty{})
			break
		}
		work, failed := workflow.PrepareChildWorkflow(child, empty{})
		if failed != nil {
			return "", failed
		}
		_, err = workflow.Select(ctx, workflow.PrepareTimer(600*time.Second), work)
	case "conditions":
		wait := func(key string) func(workflow.Context) (bool, error) {
			return func(ctx workflow.Context) (bool, error) {
				options, predicate := isOpen(key)
				return workflow.AwaitCondition(ctx, options, predicate)
			}
		}
		_, err = workflow.Parallel(ctx, wait("left"), wait("right"))
	case "children":
		call := func(ctx workflow.Context) (string, error) { return workflow.CallChildWorkflow(ctx, child, empty{}) }
		_, err = workflow.Parallel(ctx, call, call)
	case "work":
		_, err = workflow.CallActivity(ctx, work, labelled{input.Label})
	case "local", "locals":
		count := 1
		if input.Race == "locals" {
			count = max(input.Count, 2)
		}
		for number := 1; number <= count && err == nil; number++ {
			_, err = workflow.CallLocalActivity(ctx, local, labelled{strconv.Itoa(number)})
			if err == nil && number == input.Pause {
				err = workflow.Sleep(ctx, time.Second)
			}
		}
	case "local_odd":
		policy := &workflow.ActivityRetryPolicy{MaxAttempts: input.Attempts}
		_, err = workflow.CallLocalActivityWithOptions(ctx, odd, labelled{"odd"}, workflow.LocalActivityOptions{RetryPolicy: policy})
		var failed *durableworkflow.ActivityError
		if err == nil {
			err = errors.New("the workflow got a result that no payload can hold")
		} else if errors.As(err, &failed) {
			fmt.Println("failure", failed)
			err = nil
		}
	case "local_condition", "local_failing":
		label := "1"
		if input.Race == "local_failing" {
			label = "fails"
		}
		_, err = workflow.CallLocalActivity(ctx, local, labelled{label})
		var stopped *workflow.CancellationError
		if err == nil || !errors.As(err, &stopped) {
			options, predicate := isOpen("held")
			_, err = workflow.AwaitCondition(ctx, options, predicate)
		}
	default:
		return "", errors.New("no race " + input.Race)
	}
	// Mistakes in the code of a workflow for locals-v1.json. The worker fails the task because of them.
	if fault := os.Getenv("FAULT"); err == nil && fault != "" {
		if fault == "unread" {
			_, err = read()
		}
		if err == nil {
			_, err = workflow.AwaitSignal(ctx, durableworkflow.Signal[empty]("undeclared"))
		}
		return "returned", err
	}
	if err == nil && input.Reads != "" {
		input.Reads = "last"
		return "", workflow.ContinueAsNew(ctx, input)
	}
	if err == nil {
		_, err = workflow.CallActivity(ctx, durableworkflow.Activity[labelled, string](cmp.Or(os.Getenv("AFTER"), "matrix.step")), labelled{"after"})
	}
	return "returned", err
}

type refundCase struct {
	By      string `json:"by"`
	Where   string `json:"where"`
	Seconds []int  `json:"seconds"`
	Time    int    `json:"time"`
	Timer   int    `json:"timer"`
	Local   bool   `json:"local"`
	Once    bool   `json:"once"`
	Beside  int    `json:"beside"`
	Outer   bool   `json:"outer"`
	Silent  string `json:"silent"`
}

type refunding struct {
	Label   string `json:"label"`
	Seconds int    `json:"seconds"`
}

var (
	refunded = durableworkflow.Workflow[refundCase, string]("matrix.refund")
	refund   = durableworkflow.Activity[refunding, string]("matrix.refund")
	silent   = durableworkflow.Activity[empty, string]("matrix.silent")
)

// refundFlow follows a case of refunds-v1.json: a cleanup that takes a while.
func refundFlow(ctx workflow.Context, input refundCase) (string, error) {
	shielded := func(ctx workflow.Context, body func(workflow.Context) error) error {
		return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error { return body(ctx) })
	}
	call := func(number, seconds int) func(workflow.Context) error {
		return func(ctx workflow.Context) error {
			if input.Local {
				_, err := workflow.CallLocalActivity(ctx, refund, refunding{strconv.Itoa(number), seconds})
				return err
			}
			var options workflow.ActivityOptions
			if input.Once {
				options.RetryPolicy = &workflow.ActivityRetryPolicy{MaxAttempts: 1}
			}
			_, err := workflow.CallActivityWithOptions(ctx, refund, refunding{strconv.Itoa(number), seconds}, options)
			return err
		}
	}
	refunds := func(ctx workflow.Context) error {
		if input.Timer != 0 {
			if err := workflow.Sleep(ctx, time.Duration(input.Timer)*time.Second); err != nil {
				return err
			}
		}
		for number, seconds := range input.Seconds {
			if input.Beside == 0 {
				if err := call(number, seconds)(ctx); err != nil {
					return err
				}
				continue
			}
			_, err := workflow.Parallel(ctx, func(ctx workflow.Context) (string, error) { return "", call(number, seconds)(ctx) },
				func(ctx workflow.Context) (string, error) {
					return "", workflow.Sleep(ctx, time.Duration(input.Beside)*time.Second)
				})
			if err != nil {
				return err
			}
		}
		return nil
	}
	cancelledScope := func(ctx workflow.Context, scope *workflow.CancellationScope) error {
		cancel := func() error {
			if input.By != "workflow" || input.Silent != "" {
				return nil
			}
			if err := workflow.Sleep(ctx, 2*time.Second); err != nil {
				return err
			}
			return scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop", CleanupTimeout: time.Duration(input.Time) * time.Second})
		}
		if input.By == "update" {
			scopes.Store(ctx.RunID(), scope)
		}
		if input.Where == "saga_waits" {
			var saga workflow.Saga
			for number, seconds := range input.Seconds {
				saga.AddCompensation(strconv.Itoa(number), call(number, seconds))
			}
			failed := cancel()
			if failed == nil {
				failed = workflow.Sleep(ctx, 600*time.Second)
			}
			return shielded(ctx, func(ctx workflow.Context) error { return saga.Compensate(ctx, failed) })
		}
		if err := cancel(); err != nil {
			return err
		}
		if input.Where == "open" {
			if err := shielded(ctx, refunds); err != nil {
				return err
			}
		}
		if input.Where == "saga" {
			var saga workflow.Saga
			for number, seconds := range input.Seconds {
				saga.AddCompensation(strconv.Itoa(number), call(number, seconds))
			}
			_, failed := workflow.CallActivityWithOptions(ctx, refuse, labelled{"step"}, workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1}})
			// A Go saga has no shield of its own.
			err := shielded(ctx, func(ctx workflow.Context) error { return saga.Compensate(ctx, failed) })
			var refusal *durableworkflow.ActivityError
			if !errors.As(err, &refusal) {
				return err
			}
			// The refunds are done, and the next step gets the cancellation.
		}
		var err error
		if input.Silent != "" {
			// A Go scope holds no selection, so the update cancels it while the activity runs.
			scopes.Store(ctx.RunID(), scope)
			_, err = workflow.CallActivityWithOptions(ctx, silent, empty{}, workflow.ActivityOptions{
				TaskQueue: input.Silent, StartToCloseTimeout: 600 * time.Second, CancellationPolicy: workflow.ActivityCancellationWaitForStop,
				RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 1},
			})
		} else {
			err = workflow.Sleep(ctx, 600*time.Second)
		}
		if input.Where == "inside" && err != nil {
			err = errors.Join(err, shielded(ctx, refunds))
		}
		return err
	}
	body := cancelledScope
	if input.Outer {
		body = func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, cancelledScope)
		}
	}
	err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, body)
	var cancelled *workflow.CancellationError
	if err != nil && !errors.As(err, &cancelled) {
		return "", err
	}
	if input.Where == "after" {
		err = errors.Join(err, shielded(ctx, refunds))
	}
	if input.By == "client" {
		return "", err
	}
	return workflow.CallActivity(ctx, step, labelled{"after"})
}

func race(ctx workflow.Context, input raceCase) (string, error) {
	if input.Parent != "" {
		id := input.Parent
		input.Parent = ""
		_, err := workflow.CallChildWorkflowWithOptions(ctx, raced, input, workflow.ChildWorkflowOptions{WorkflowID: id})
		var ended *durableworkflow.ChildWorkflowError
		if errors.As(err, &ended) {
			return "the child ended", nil
		}
		return "the child finished", err
	}
	went := false
	ctx = workflow.WithValue(ctx, wentKey{}, &went)
	isOpen := func(key string) (workflow.ConditionOptions, func() bool) {
		return workflow.ConditionOptions{Key: key, Revision: "v1"}, func() bool { return went }
	}
	if other := os.Getenv("REPLAY_CLEANUP"); other != "" {
		input.Cleanup = other
	}
	clean := func(ctx workflow.Context) error {
		_, err := workflow.CallActivityWithOptions(ctx, cleanup, labelled{"1"}, workflow.ActivityOptions{RetryPolicy: &workflow.ActivityRetryPolicy{MaxAttempts: 5}})
		return err
	}
	refused := func(ctx workflow.Context) error { return tidy(ctx, "refused", isOpen) }
	result, err := interrupted(ctx, input, isOpen)
	var cancelled *workflow.CancellationError
	if input.Cleanup == "uncaught" || !errors.As(err, &cancelled) {
		return result, err
	}
	switch input.Cleanup {
	case "continue":
		return "", workflow.ContinueAsNew(ctx, input)
	case "own_error":
		return "", errors.Join(err, errors.New("the card is closed"))
	case "saga", "saga_refused":
		var saga workflow.Saga
		if input.Cleanup == "saga" {
			saga.AddCompensation("1", clean)
		} else {
			saga.AddCompensation("1", refused)
		}
		return "", saga.Compensate(ctx, err)
	}
	// Go's shield is a scope, which holds no group and no race. The cleanup needs none, also after a scope.
	if failed := tidy(ctx, input.Cleanup, isOpen); failed != nil {
		return "", failed
	}
	if failed := clean(ctx); failed != nil {
		return "", failed
	}
	if input.Ends == "own_error" {
		return "", errors.Join(err, errors.New("the card is closed"))
	}
	if input.Cleanup == "returns" || input.Ends == "returns" {
		return "returned", nil
	}
	return "", err
}

func main() {
	var registry worker.Registry
	must := func(err error) {
		if err != nil {
			panic(err)
		}
	}
	echo := func(_ context.Context, input labelled) (string, error) { return input.Label, nil }
	must(worker.RegisterWorkflow(&registry, exit, run))
	must(worker.RegisterWorkflow(&registry, child, func(workflow.Context, empty) (string, error) { return "child", nil }))
	must(worker.RegisterWorkflow(&registry, raced, race))
	must(worker.RegisterWorkflow(&registry, kept, keep))
	must(worker.RegisterWorkflow(&registry, unwritable, writes))
	must(registerMisread(&registry))
	must(worker.RegisterActivity(&registry, give, giveValue))
	must(worker.RegisterActivity(&registry, beats, beatOnce))
	must(worker.RegisterWorkflow(&registry, reports, runReports))
	must(worker.RegisterActivity(&registry, heavy, reportOnce))
	must(worker.RegisterUpdate(&registry, reports, answer, answerLarge))
	must(worker.RegisterQuery(&registry, reports, told, tellLarge))
	must(worker.RegisterSignal(&registry, raced, open, func(ctx workflow.Context, _ empty) error {
		*ctx.Value(wentKey{}).(*bool) = true
		return nil
	}))
	for _, signal := range []durableworkflow.SignalRef[empty]{arrive, other} {
		must(worker.RegisterSignal(&registry, raced, signal, func(workflow.Context, empty) error { return nil }))
	}
	must(worker.RegisterQuery(&registry, raced, trace, func(workflow.ReadOnlyContext, empty) ([]string, error) { return []string{"replayed"}, nil }))
	must(worker.RegisterActivity(&registry, step, echo))
	must(worker.RegisterActivity(&registry, cleanup, echo))
	must(registerMessages(&registry))
	must(registerChildren(&registry))
	must(registerHandles(&registry))
	must(registerLosers(&registry))
	must(registerCheckpoints(&registry))
	must(registerConflicts(&registry))
	must(registerSteps(&registry))
	must(registerLayers(&registry))
	must(registerOverlaps(&registry))
	must(registerPrograms(&registry))
	must(registerValues(&registry))
	must(worker.RegisterWorkflow(&registry, refunded, refundFlow))
	must(worker.RegisterActivity(&registry, refund, func(_ context.Context, input refunding) (string, error) {
		fmt.Println("refund", input.Label)
		time.Sleep(time.Duration(input.Seconds) * time.Second)
		return input.Label, nil
	}))
	must(worker.RegisterActivity(&registry, refuse, func(context.Context, labelled) (string, error) { return "", errors.New("the card is closed") }))
	must(worker.RegisterWorkflow(&registry, refusing, func(workflow.Context, empty) (string, error) { return "", errors.New("the card is closed") }))
	must(worker.RegisterActivity(&registry, quick, echo))
	must(worker.RegisterActivity(&registry, work, func(_ context.Context, input labelled) (string, error) {
		fmt.Println("work", input.Label)
		time.Sleep(5 * time.Second)
		return input.Label, nil
	}))
	must(worker.RegisterActivity(&registry, odd, func(_ context.Context, input labelled) (uint64, error) {
		fmt.Println("local", input.Label)
		return math.MaxUint64, nil // no payload can hold it
	}))
	must(worker.RegisterActivity(&registry, local, func(ctx context.Context, input labelled) (string, error) {
		fmt.Println("local", input.Label)
		for beat := 0; ; beat++ {
			if os.Getenv("BEATS") != "" && beat%10 == 0 {
				if err := worker.RecordActivityHeartbeat(ctx, worker.ActivityProgress{}); err != nil {
					return "", err
				}
			}
			_, all := os.Stat(os.Getenv("RELEASE"))
			_, one := os.Stat(os.Getenv("RELEASE") + "-" + input.Label)
			if all == nil || one == nil {
				if input.Label == "fails" {
					return "", errors.New("it fails")
				}
				return input.Label, nil
			}
			time.Sleep(50 * time.Millisecond)
		}
	}))
	must(worker.RegisterQuery(&registry, exit, trace, func(workflow.ReadOnlyContext, empty) ([]string, error) { return []string{"replayed"}, nil }))
	must(worker.RegisterUpdate(&registry, refunded, giveIn, func(ctx workflow.Context, seconds labelled) (string, error) {
		found, _ := scopes.Load(ctx.RunID())
		scope, ok := found.(*workflow.CancellationScope)
		if !ok {
			return "", errors.New("no scope is open")
		}
		limit, err := time.ParseDuration(seconds.Label)
		if err != nil {
			return "", err
		}
		return scope.ID(), scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop", CleanupTimeout: limit})
	}))
	cancelScope := func(ctx workflow.Context, _ labelled) (string, error) {
		found, _ := scopes.Load(ctx.RunID())
		scope, ok := found.(*workflow.CancellationScope)
		if !ok {
			return "", errors.New("no scope is open")
		}
		return scope.ID(), scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "stop"})
	}
	must(worker.RegisterUpdate(&registry, exit, stop, cancelScope))
	must(worker.RegisterUpdate(&registry, refunded, stop, cancelScope))
	if file := os.Getenv("REPLAY"); file != "" {
		export, err := os.ReadFile(file)
		must(err)
		if err := worker.ReplayExport(context.Background(), &registry, export); err != nil {
			fmt.Println("replay:", err)
			os.Exit(1)
		}
		fmt.Println("replay ok")
		return
	}
	cache, _ := strconv.Atoi(os.Getenv("CACHE_SIZE"))
	workerID := os.Getenv("WORKER_ID")
	if workerID == "" {
		workerID = fmt.Sprintf("%s-%d", os.Getenv("TASK_QUEUE"), os.Getpid())
	}
	ctx, done := signal.NotifyContext(context.Background(), syscall.SIGTERM)
	defer done()
	fmt.Println("ready")
	shutdown := 10 * time.Second
	if seconds, err := strconv.Atoi(os.Getenv("SHUTDOWN")); err == nil {
		shutdown = time.Duration(seconds) * time.Second
	} else if os.Getenv("SHUTDOWN") == "default" {
		shutdown = 0
	}
	polls := 2 * time.Second
	if seconds, err := strconv.Atoi(os.Getenv("POLL_SECONDS")); err == nil {
		polls = time.Duration(seconds) * time.Second
	}
	err := worker.New(&registry, worker.Config{
		Endpoint: os.Getenv("DW_SERVER_URL"), Token: os.Getenv("DW_AUTH_TOKEN"), Namespace: "default", TaskQueue: os.Getenv("TASK_QUEUE"),
		WorkerID: workerID, PollTimeout: polls, ShutdownTimeout: shutdown,
		StickyExecution: cache > 0, StickyCacheSize: cache, Logger: slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelWarn})),
	}).Run(ctx)
	if err != nil && ctx.Err() == nil {
		fmt.Println("error:", err)
		os.Exit(1)
	}
}
