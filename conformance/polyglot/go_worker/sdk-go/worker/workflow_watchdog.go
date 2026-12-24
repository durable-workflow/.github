package worker

import (
	"bytes"
	"context"
	"log/slog"
	"runtime"
	"strings"
	"sync"
	"time"
)

type workflowWatch struct {
	ctx      context.Context
	logger   *slog.Logger
	after    time.Duration
	workflow string
	runID    string

	mu              sync.Mutex
	timer           *time.Timer
	serial          uint64
	closed          bool
	goroutineHeader []byte
}

func newWorkflowWatch(ctx context.Context, logger *slog.Logger, after time.Duration, workflow, runID string) *workflowWatch {
	if after == 0 {
		return nil
	}
	return &workflowWatch{
		ctx: ctx, logger: logger, after: after, workflow: workflow, runID: runID,
	}
}

func (w *workflowWatch) run(callback func()) {
	if w == nil {
		callback()
		return
	}
	header := currentGoroutineHeader()
	w.mu.Lock()
	w.goroutineHeader = header
	w.mu.Unlock()
	w.arm()
	defer w.disarm()
	callback()
}

func (w *workflowWatch) pause() func() {
	if w != nil {
		w.disarm()
	}
	return w.arm
}

func (w *workflowWatch) arm() {
	if w == nil {
		return
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.closed {
		return
	}
	w.stopTimer()
	serial := w.serial
	header := w.goroutineHeader
	w.timer = time.AfterFunc(w.after, func() { w.warn(serial, header) })
}

func (w *workflowWatch) disarm() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.stopTimer()
}

func (w *workflowWatch) stop() {
	if w == nil {
		return
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	w.closed = true
	w.stopTimer()
}

func (w *workflowWatch) stopTimer() {
	w.serial++
	if w.timer != nil {
		w.timer.Stop()
		w.timer = nil
	}
}

func (w *workflowWatch) warn(serial uint64, header []byte) {
	if !w.running(serial) {
		return
	}
	stack := workflowStack(header)
	if !w.running(serial) {
		return
	}
	w.logger.WarnContext(w.ctx, "Go workflow code has not yielded",
		"workflow_type", w.workflow, "run_id", w.runID, "branch", "root",
		"threshold", w.after, "stack", stack)
}

func (w *workflowWatch) running(serial uint64) bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return !w.closed && w.timer != nil && serial == w.serial
}

func currentGoroutineHeader() []byte {
	var buffer [128]byte
	n := runtime.Stack(buffer[:], false)
	line, _, _ := bytes.Cut(buffer[:n], []byte("\n"))
	identity, _, found := bytes.Cut(line, []byte(" ["))
	if !found || !bytes.HasPrefix(identity, []byte("goroutine ")) {
		return nil
	}
	return append(identity, ' ')
}

func workflowStack(header []byte) string {
	if len(header) == 0 {
		return ""
	}
	// Match the caller's stack header and discard the other goroutines.
	// Bound the sample even when the process has many goroutines.
	for size := 64 << 10; size <= 4<<20; size *= 2 {
		buffer := make([]byte, size)
		n := runtime.Stack(buffer, true)
		sample := buffer[:n]
		if n == len(buffer) {
			separator := bytes.LastIndex(sample, []byte("\n\n"))
			sample = sample[:max(0, separator)]
		}
		for stack := range bytes.SplitSeq(sample, []byte("\n\n")) {
			if bytes.HasPrefix(stack, header) {
				return watchStackFrames(stack)
			}
		}
		if n < len(buffer) {
			break
		}
	}
	return ""
}

func watchStackFrames(stack []byte) string {
	var result strings.Builder
	for line := range bytes.SplitSeq(stack, []byte("\n")) {
		// Frame arguments may contain application data. Keep frame names and
		// locations while dropping the parenthesized arguments.
		if !bytes.HasPrefix(line, []byte("\t")) && bytes.HasSuffix(line, []byte(")")) {
			if args := bytes.LastIndexByte(line, '('); args > 0 {
				line = line[:args]
			}
		}
		result.Write(line)
		result.WriteByte('\n')
	}
	return strings.TrimSpace(result.String())
}
