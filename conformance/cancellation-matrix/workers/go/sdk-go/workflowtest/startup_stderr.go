package workflowtest

import (
	"fmt"
	"strings"
	"sync"
)

const maxStartupStderr = 2048

type startupStderr struct {
	mu          sync.Mutex
	tail        []byte
	truncated   bool
	credentials []string
}

// Write drains stderr throughout the server's life while retaining a bounded tail.
func (s *startupStderr) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(p) >= maxStartupStderr {
		s.truncated = s.truncated || len(s.tail) != 0 || len(p) > maxStartupStderr
		s.tail = append(s.tail[:0], p[len(p)-maxStartupStderr:]...)
		return len(p), nil
	}
	if excess := len(s.tail) + len(p) - maxStartupStderr; excess > 0 {
		s.truncated = true
		s.tail = s.tail[:copy(s.tail, s.tail[excess:])]
	}
	s.tail = append(s.tail, p...)
	return len(p), nil
}

func (s *startupStderr) suffix() string {
	s.mu.Lock()
	tail, truncated := string(s.tail), s.truncated
	s.mu.Unlock()

	// Either truncated edge may cut through a credential. Show only complete
	// lines and redact before making any bytes visible to the test log.
	if truncated {
		_, tail, _ = strings.Cut(tail, "\n")
	}
	last := strings.LastIndexByte(tail, '\n')
	if last == -1 {
		return ""
	}
	tail = strings.TrimSpace(tail[:last])
	for _, credential := range s.credentials {
		if credential != "" {
			tail = strings.ReplaceAll(tail, credential, "[redacted]")
		}
	}
	if tail == "" {
		return ""
	}
	return fmt.Sprintf(" (dw stderr tail %q)", tail)
}
