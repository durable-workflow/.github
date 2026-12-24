package transport

import (
	"context"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"go.durable-workflow.com/sdk/metrics"
)

var metricRoutes = []string{
	"/cluster/info",
	"/external-payloads/v1/{reference_id}",
	"/namespaces",
	"/namespaces/{name}",
	"/namespaces/{name}/external-storage",
	"/workflows",
	"/workflows/{workflow_id}/runs",
	"/workflows/{workflow_id}/runs/{run_id}",
	"/workflows/{workflow_id}/runs/{run_id}/history",
	"/workflows/{workflow_id}/runs/{run_id}/signal/{name}",
	"/workflows/{workflow_id}/runs/{run_id}/query/{name}",
	"/workflows/{workflow_id}/runs/{run_id}/update/{name}",
	"/workflows/{workflow_id}/runs/{run_id}/cancel",
	"/workflows/{workflow_id}/updates/{update_id}",
	"/worker/register",
	"/worker/heartbeat",
	"/worker/registrations/{worker_id}/deregister",
	"/worker/workflow-tasks/poll",
	"/worker/workflow-tasks/{task_id}/history",
	"/worker/workflow-tasks/{task_id}/complete",
	"/worker/workflow-tasks/{task_id}/fail",
	"/worker/query-tasks/poll",
	"/worker/query-tasks/{task_id}/complete",
	"/worker/query-tasks/{task_id}/fail",
	"/worker/activity-tasks/poll",
	"/worker/activity-tasks/{task_id}/complete",
	"/worker/activity-tasks/{task_id}/fail",
	"/worker/activity-tasks/{task_id}/status",
	"/worker/activity-tasks/{task_id}/acknowledge-cancellation",
	"/worker/activity-tasks/{task_id}/heartbeat",
	"/worker/activity-tasks/{task_id}/renew-lease",
}

var metricRouteParts = func() [][]string {
	parts := make([][]string, len(metricRoutes))
	for i, route := range metricRoutes {
		parts[i] = strings.Split(strings.TrimPrefix(route, "/"), "/")
	}
	return parts
}()

func metricRoute(path string) string {
	path, _, _ = strings.Cut(path, "?")
	path, _, _ = strings.Cut(path, "#")
	parts := strings.Split(strings.TrimPrefix(path, "/api/"), "/")
	for index, template := range metricRouteParts {
		if len(template) != len(parts) {
			continue
		}
		match := true
		for i, term := range template {
			if term != parts[i] && (!strings.HasPrefix(term, "{") || parts[i] == "") {
				match = false
				break
			}
		}
		if match {
			return metricRoutes[index]
		}
	}
	return "unknown"
}

func (c *HTTP) recordRequest(ctx context.Context, method, path string, status int, duration time.Duration, err error) {
	statusLabel := "none"
	if status != 0 {
		statusLabel = strconv.Itoa(status)
	}
	outcome := "ok"
	switch {
	case errors.Is(err, context.Canceled):
		outcome = "canceled"
	case errors.Is(err, context.DeadlineExceeded):
		outcome = "deadline_exceeded"
	case status != 0 && (status < http.StatusOK || status >= http.StatusMultipleChoices):
		outcome = "http_error"
	case err != nil:
		var request *Error
		if errors.As(err, &request) {
			outcome = request.Code
		} else {
			outcome = "invalid_request"
		}
	}
	tags := []metrics.Tag{
		{Key: "method", Value: method},
		{Key: "route", Value: metricRoute(path)},
		{Key: "plane", Value: c.metricPlane},
		{Key: "status_code", Value: statusLabel},
		{Key: "outcome", Value: outcome},
	}
	c.metrics.Increment(ctx, metrics.ClientRequests, 1, tags...)
	c.metrics.Record(ctx, metrics.ClientRequestDurationSeconds, duration.Seconds(), tags...)
}
