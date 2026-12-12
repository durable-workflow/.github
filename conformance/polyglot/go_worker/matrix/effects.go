package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"time"

	"go.durable-workflow.com/sdk/worker"
)

// recoverEffect commits the second-step reversal in the downstream service.
// The first attempt then waits for the runner to kill this worker; the retry
// must receive the original reversal for the same operation key.
func recoverEffect(ctx context.Context, marker string) error {
	info, ok := worker.ActivityInfoFromContext(ctx)
	if !ok || info.AttemptID == "" {
		return errors.New("compensation is missing its activity attempt identity")
	}
	body, err := json.Marshal(map[string]any{
		"operation_key": marker + ":undo-second",
		"attempt_id":    info.AttemptID,
		"input":         map[string]string{"operation": "undo-second", "marker": marker},
	})
	if err != nil {
		return err
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, required("ACTIVITY_EFFECTS_URL")+"/effects", bytes.NewReader(body))
	if err != nil {
		return err
	}
	request.Header.Set("Content-Type", "application/json")
	response, err := (&http.Client{Timeout: 5 * time.Second}).Do(request)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if response.StatusCode/100 != 2 {
		return fmt.Errorf("downstream compensation returned HTTP %d", response.StatusCode)
	}
	var receipt struct {
		Reused *bool `json:"reused"`
	}
	if err := json.NewDecoder(response.Body).Decode(&receipt); err != nil {
		return err
	}
	if receipt.Reused == nil || *receipt.Reused != (info.AttemptNumber == 2) {
		return errors.New("Unexpected downstream compensation receipt.")
	}
	if info.AttemptNumber == 1 {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(45 * time.Second):
		}
		return errors.New("Fixture did not stop the first compensation worker.")
	}
	return nil
}
