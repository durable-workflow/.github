// Package streamname checks workflow stream names and retention against the
// Server's workflow-streams contract, version 1.
package streamname

import (
	"errors"
	"fmt"
	"regexp"
	"time"
)

var pattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:-]{0,190}$`)

// MaxRetention is the longest the Server keeps a closed stream.
const MaxRetention = 30 * 24 * time.Hour

// MaxReasonBytes bounds a stream's error reason.
const MaxReasonBytes = 191

// Check refuses a name the Server would refuse.
func Check(name string) error {
	if !pattern.MatchString(name) {
		return fmt.Errorf("workflow stream name %q must be 1 to 191 letters, digits, '.', '_', ':' or '-', starting with a letter or digit", name)
	}
	return nil
}

// Retention converts a positive whole-second retention to seconds.
func Retention(retention time.Duration) (int64, error) {
	if retention < time.Second || retention > MaxRetention || retention%time.Second != 0 {
		return 0, errors.New("workflow stream retention must be whole seconds from 1 second to 30 days")
	}
	return int64(retention / time.Second), nil
}

// Reason refuses an error reason the Server would refuse.
func Reason(reason string) error {
	if reason == "" || len(reason) > MaxReasonBytes {
		return fmt.Errorf("a workflow stream error reason must be 1 to %d bytes", MaxReasonBytes)
	}
	return nil
}
