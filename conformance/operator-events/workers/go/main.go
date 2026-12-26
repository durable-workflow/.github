// The Go worker of the operator-event check: ordinary workflows, written as in the guides, with default settings.
package main

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	dw "go.durable-workflow.com/sdk"
	"go.durable-workflow.com/sdk/worker"
	"go.durable-workflow.com/sdk/workflow"
)

type plan struct {
	ID      string    `json:"id"`
	Queue   string    `json:"queue"`
	Timer   int       `json:"timer"`
	Seconds []float64 `json:"seconds"`
	Open    bool      `json:"open"`
	Packed  []int     `json:"packed"`
}

type step struct {
	ID      string  `json:"id"`
	Step    string  `json:"step"`
	Seconds float64 `json:"seconds"`
}

type approval struct {
	By string `json:"by"`
}

type note struct {
	Text string `json:"text"`
}

type item struct {
	Number int `json:"number"`
}

type cart struct {
	items  []int
	closed bool
}

type (
	notesKey struct{}
	cartKey  struct{}
)

var (
	orderFlow     = dw.Workflow[plan, string]("shop.order")
	approvalFlow  = dw.Workflow[plan, string]("shop.approval")
	parcelFlow    = dw.Workflow[plan, string]("shop.parcel")
	fulfilFlow    = dw.Workflow[plan, string]("shop.fulfil")
	tripFlow      = dw.Workflow[plan, string]("shop.trip")
	cancelledFlow = dw.Workflow[plan, string]("shop.cancelled")
	changeFlow    = dw.Workflow[plan, string]("shop.change")
	quotedFlow    = dw.Workflow[plan, string]("shop.quoted")
	tidiedFlow    = dw.Workflow[plan, string]("shop.tidied")
	doStep        = dw.Activity[step, string]("shop.step")
	check         = dw.Activity[step, string]("shop.check")
	charge        = dw.Activity[step, string]("shop.charge")
	quote         = dw.Activity[step, string]("shop.quote")
	approve       = dw.Signal[approval]("approve")
	cartFlow      = dw.Workflow[plan, string]("shop.cart")
	addItem       = dw.Signal[item]("item")
	addNow        = dw.Update[item, int]("add")
	closeCart     = dw.Signal[approval]("close")
	changeOrder   = dw.Update[note, string]("change")
	addNote       = dw.Update[note, int]("add-note")
)

func (p plan) work(name string, number int) step {
	return step{ID: p.ID, Step: name, Seconds: p.Seconds[number]}
}

func order(ctx workflow.Context, p plan) (string, error) {
	if _, err := workflow.CallActivity(ctx, doStep, p.work("reserve", 0)); err != nil {
		return "", err
	}
	if err := workflow.Sleep(ctx, time.Duration(p.Timer)*time.Second); err != nil {
		return "", err
	}
	if _, err := workflow.CallLocalActivity(ctx, check, p.work("check", 1)); err != nil {
		return "", err
	}
	if _, err := workflow.CallActivity(ctx, doStep, p.work("ship", 2)); err != nil {
		return "", err
	}
	return "shipped", nil
}

func approved(ctx workflow.Context, p plan) (string, error) {
	notes := &[]string{}
	ctx = workflow.WithValue(ctx, notesKey{}, notes)
	if _, err := workflow.CallActivity(ctx, doStep, p.work("reserve", 0)); err != nil {
		return "", err
	}
	given, err := workflow.AwaitSignal(ctx, approve)
	if err != nil {
		return "", err
	}
	if _, err := workflow.CallActivity(ctx, doStep, p.work("ship", 1)); err != nil {
		return "", err
	}
	return fmt.Sprintf("%s %d", given.By, len(*notes)), nil
}

func parcel(ctx workflow.Context, p plan) (string, error) {
	if _, err := workflow.CallActivity(ctx, doStep, p.work("pack", 0)); err != nil {
		return "", err
	}
	if err := workflow.Sleep(ctx, time.Duration(p.Timer)*time.Second); err != nil {
		return "", err
	}
	if _, err := workflow.CallActivity(ctx, doStep, p.work("ship", 1)); err != nil {
		return "", err
	}
	return "parcel", nil
}

func fulfil(ctx workflow.Context, p plan) (string, error) {
	child := func(number int) func(workflow.Context) (string, error) {
		return func(ctx workflow.Context) (string, error) {
			input := p
			input.ID = fmt.Sprintf("%s-%d", p.ID, number)
			return workflow.CallChildWorkflowWithOptions(ctx, parcelFlow, input, workflow.ChildWorkflowOptions{
				WorkflowID: input.ID, TaskQueue: p.Queue, ParentClosePolicy: workflow.ParentCloseTerminate,
			})
		}
	}
	parcels, err := workflow.Parallel(ctx, child(1), child(2))
	if err != nil {
		return "", err
	}
	return parcels[0] + " " + parcels[1], nil
}

func trip(ctx workflow.Context, p plan) (string, error) {
	saga := workflow.NewSaga(workflow.SagaOptions{})
	refund := func(name string, number int) {
		saga.AddCompensation(name, func(ctx workflow.Context) error {
			_, err := workflow.CallActivity(ctx, doStep, p.work(name, number))
			return err
		})
	}
	if _, err := workflow.CallActivity(ctx, doStep, p.work("flight", 0)); err != nil {
		return "", saga.Compensate(ctx, err)
	}
	refund("refund-flight", 1)
	if _, err := workflow.CallActivity(ctx, doStep, p.work("hotel", 2)); err != nil {
		return "", saga.Compensate(ctx, err)
	}
	refund("refund-hotel", 3)
	if _, err := workflow.CallActivity(ctx, charge, p.work("charge", 4)); err != nil {
		return "", saga.Compensate(ctx, err)
	}
	return "booked", nil
}

func refundShielded(ctx workflow.Context, p plan) error {
	return workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		_, err := workflow.CallActivity(ctx, doStep, p.work("refund", 1))
		return err
	})
}

func cancelled(ctx workflow.Context, p plan) (string, error) {
	var shipped string
	err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		var err error
		shipped, err = workflow.CallActivity(ctx, doStep, p.work("ship", 0))
		return err
	})
	var request *workflow.CancellationError
	if errors.As(err, &request) {
		return "", errors.Join(err, refundShielded(ctx, p))
	}
	return shipped, err
}

// quoted runs a long local activity, which stops when the run is cancelled.
func quoted(ctx workflow.Context, p plan) (string, error) {
	_, err := workflow.CallLocalActivity(ctx, quote, p.work("quote", 0))
	if err == nil {
		_, err = workflow.CallActivity(ctx, doStep, p.work("ship", 2))
	}
	var request *workflow.CancellationError
	if errors.As(err, &request) {
		return "", errors.Join(err, refundShielded(ctx, p))
	}
	return "ship", err
}

// tidied refunds with a long local activity.
func tidied(ctx workflow.Context, p plan) (string, error) {
	shipped, err := workflow.CallActivity(ctx, doStep, p.work("ship", 0))
	var request *workflow.CancellationError
	if errors.As(err, &request) {
		refund := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := workflow.CallLocalActivity(ctx, check, p.work("refund", 1))
			return err
		})
		return "", errors.Join(err, refund)
	}
	return shipped, err
}

func change(ctx workflow.Context, p plan) (string, error) {
	err := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
		_, err := workflow.CallActivity(ctx, doStep, p.work("old", 0))
		return err
	})
	result := "kept"
	var request *workflow.CancellationError
	if errors.As(err, &request) {
		result, err = "changed", refundShielded(ctx, p)
	}
	if err != nil {
		return "", err
	}
	if _, err := workflow.CallActivity(ctx, doStep, p.work("ship", 2)); err != nil {
		return "", err
	}
	return result, nil
}

func changeNow(ctx workflow.Context, _ note) (string, error) {
	// The scope that the workflow is waiting in.
	scope := workflow.CurrentCancellationScope(ctx)
	if scope == nil {
		return "too late", nil
	}
	return "asked", scope.Cancel(ctx, workflow.ScopeCancelOptions{Reason: "the order has changed"})
}

// takeItems takes items until the customer closes the cart. After every third item it continues as new.
func takeItems(ctx workflow.Context, p plan) (string, error) {
	result, err := pack(workflow.WithValue(ctx, cartKey{}, &cart{}), p)
	var request *workflow.CancellationError
	if errors.As(err, &request) {
		refund := workflow.WithCancellationScope(ctx, workflow.CancellationScopeOptions{Shielded: true}, func(ctx workflow.Context, _ *workflow.CancellationScope) error {
			_, err := workflow.CallActivity(ctx, doStep, p.work("refund", 2))
			return err
		})
		return "", errors.Join(err, refund)
	}
	return result, err
}

func pack(ctx workflow.Context, p plan) (string, error) {
	mine := ctx.Value(cartKey{}).(*cart)
	if !p.Open {
		if _, err := workflow.CallActivity(ctx, doStep, p.work("open", 0)); err != nil {
			return "", err
		}
	}
	for done := 0; ; {
		options := workflow.ConditionOptions{Key: fmt.Sprintf("item-%d", done), Revision: "v1"}
		if _, err := workflow.AwaitCondition(ctx, options, func() bool { return mine.closed || len(mine.items) > done }); err != nil {
			return "", err
		}
		if len(mine.items) == done {
			return strings.Trim(strings.ReplaceAll(fmt.Sprint(p.Packed), " ", ","), "[]"), nil
		}
		number := mine.items[done]
		if _, err := workflow.CallActivity(ctx, doStep, p.work(fmt.Sprintf("pack-%d", number), 1)); err != nil {
			return "", err
		}
		p.Packed = append(p.Packed, number)
		done++
		if done >= 3 && len(mine.items) == done && !mine.closed {
			p.Open = true
			return "", workflow.ContinueAsNew(ctx, p)
		}
	}
}

func write(what step, phase string) error {
	line, err := json.Marshal(map[string]any{
		"t": float64(time.Now().UnixMicro()) / 1e6, "worker": os.Getenv("WORKER_NAME"), "id": what.ID, "step": what.Step, "phase": phase,
	})
	if err != nil {
		return err
	}
	steps, err := os.OpenFile(os.Getenv("STEPS_FILE"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	_, err = steps.Write(append(line, '\n'))
	return errors.Join(err, steps.Close())
}

func run(_ context.Context, what step) (string, error) {
	if err := write(what, "start"); err != nil {
		return "", err
	}
	time.Sleep(time.Duration(what.Seconds * float64(time.Second)))
	return what.Step, write(what, "end")
}

func stoppable(ctx context.Context, what step) (string, error) {
	if err := write(what, "start"); err != nil {
		return "", err
	}
	select {
	case <-ctx.Done():
		return "", context.Cause(ctx)
	case <-time.After(time.Duration(what.Seconds * float64(time.Second))):
		return what.Step, write(what, "end")
	}
}

func refuse(ctx context.Context, what step) (string, error) {
	if _, err := run(ctx, what); err != nil {
		return "", err
	}
	return "", &dw.ApplicationError{Type: "shop.card_refused", Message: "The card is refused.", NonRetryable: true}
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	var registry worker.Registry
	if err := errors.Join(
		worker.RegisterWorkflow(&registry, orderFlow, order),
		worker.RegisterWorkflow(&registry, approvalFlow, approved),
		worker.RegisterSignal(&registry, approvalFlow, approve, func(workflow.Context, approval) error { return nil }),
		worker.RegisterUpdate(&registry, approvalFlow, addNote, func(ctx workflow.Context, added note) (int, error) {
			notes := ctx.Value(notesKey{}).(*[]string)
			*notes = append(*notes, added.Text)
			return len(*notes), nil
		}),
		worker.RegisterWorkflow(&registry, parcelFlow, parcel),
		worker.RegisterWorkflow(&registry, fulfilFlow, fulfil),
		worker.RegisterWorkflow(&registry, tripFlow, trip),
		worker.RegisterWorkflow(&registry, cancelledFlow, cancelled),
		worker.RegisterWorkflow(&registry, changeFlow, change),
		worker.RegisterWorkflow(&registry, quotedFlow, quoted),
		worker.RegisterWorkflow(&registry, tidiedFlow, tidied),
		worker.RegisterUpdate(&registry, changeFlow, changeOrder, changeNow),
		worker.RegisterWorkflow(&registry, cartFlow, takeItems),
		worker.RegisterSignal(&registry, cartFlow, addItem, func(ctx workflow.Context, added item) error {
			mine := ctx.Value(cartKey{}).(*cart)
			mine.items = append(mine.items, added.Number)
			return nil
		}),
		worker.RegisterUpdate(&registry, cartFlow, addNow, func(ctx workflow.Context, added item) (int, error) {
			mine := ctx.Value(cartKey{}).(*cart)
			mine.items = append(mine.items, added.Number)
			return len(mine.items), nil
		}),
		worker.RegisterSignal(&registry, cartFlow, closeCart, func(ctx workflow.Context, _ approval) error {
			ctx.Value(cartKey{}).(*cart).closed = true
			return nil
		}),
		worker.RegisterActivity(&registry, doStep, run),
		worker.RegisterActivity(&registry, check, run),
		worker.RegisterActivity(&registry, charge, refuse),
		worker.RegisterActivity(&registry, quote, stoppable),
	); err != nil {
		log.Fatal(err)
	}
	w := worker.New(&registry, worker.Config{
		Endpoint:        os.Getenv("DURABLE_WORKFLOW_SERVER_URL"),
		Token:           os.Getenv("DURABLE_WORKFLOW_AUTH_TOKEN"),
		TaskQueue:       os.Getenv("TASK_QUEUE"),
		WorkerID:        "shop-" + rand.Text(),
		LocalActivities: true,
	})
	if err := w.Run(ctx); err != nil && !errors.Is(err, context.Canceled) {
		log.Fatal(err)
	}
}
