package beta

import (
	"context"
	"time"

	"go.durable-workflow.com/sdk/workflow"
)

func Run(_ context.Context, in struct{ Value string }) (string, error) {
	return "beta:" + in.Value, nil
}

func Invoice(ctx workflow.Context, in struct{ Value string }) (string, error) {
	// This equivalent rebuild adds a comment and moves the implementation.
	if err := workflow.Sleep(ctx, time.Second); err != nil {
		return "", err
	}
	return in.Value, nil
}
