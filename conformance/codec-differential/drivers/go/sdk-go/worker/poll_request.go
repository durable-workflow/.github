package worker

import (
	"crypto/rand"
	"errors"
	"net/http"

	"go.durable-workflow.com/sdk/internal/transport"
)

// pollRequest identifies one task family's current poll. Native answers a
// poll that repeats an ID with the task it leased to the first one, so a task
// whose answer was lost isn't held until its lease ends. Each family has one
// poll open at a time, and its slot guards the value.
type pollRequest struct {
	id string
}

// current returns the ID to send, a new one unless the last poll must repeat.
func (poll *pollRequest) current() string {
	if poll.id == "" {
		poll.id = "go-poll-" + rand.Text()
	}
	return poll.id
}

// answered keeps the ID for the next poll only when the Server may have
// leased a task that this worker didn't receive.
func (poll *pollRequest) answered(err error) {
	var failed *transport.Error
	if errors.As(err, &failed) && (failed.StatusCode == 0 || failed.StatusCode == http.StatusTooManyRequests ||
		failed.StatusCode >= http.StatusInternalServerError || failed.Code == "response_read_failed") {
		return
	}
	poll.id = ""
}
