package alpha

import (
	"context"
	"time"

	"go.durable-workflow.com/sdk/workflow"
)

func Run(_ context.Context, in struct{ Value string }) (string, error) {
	return "alpha:" + in.Value, nil
}

func Invoice(ctx workflow.Context, in struct{ Value string }) (string, error) {
	if err := workflow.Sleep(ctx, time.Second); err != nil {
		return "", err
	}
	return in.Value, nil
}
