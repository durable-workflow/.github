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

type notesKey struct{}

var (
	orderFlow     = dw.Workflow[plan, string]("shop.order")
	approvalFlow  = dw.Workflow[plan, string]("shop.approval")
	parcelFlow    = dw.Workflow[plan, string]("shop.parcel")
	fulfilFlow    = dw.Workflow[plan, string]("shop.fulfil")
	tripFlow      = dw.Workflow[plan, string]("shop.trip")
	cancelledFlow = dw.Workflow[plan, string]("shop.cancelled")
	changeFlow    = dw.Workflow[plan, string]("shop.change")
	doStep        = dw.Activity[step, string]("shop.step")
	check         = dw.Activity[step, string]("shop.check")
	charge        = dw.Activity[step, string]("shop.charge")
	approve       = dw.Signal[approval]("approve")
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
		worker.RegisterUpdate(&registry, changeFlow, changeOrder, changeNow),
		worker.RegisterActivity(&registry, doStep, run),
		worker.RegisterActivity(&registry, check, run),
		worker.RegisterActivity(&registry, charge, refuse),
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
