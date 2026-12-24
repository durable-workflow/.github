package workflow

import (
	"crypto/rand"
	"encoding/binary"
	"fmt"

	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// RandomInt64 generates a random integer over the full int64 range and records
// it as a side effect. Replay returns the recorded value. An uncommitted task
// can generate a different value on retry.
func RandomInt64(ctx Context) (int64, error) {
	return sideEffect(ctx, workflowcontext.Caller(), func() (int64, error) {
		var bits [8]byte
		rand.Read(bits[:])
		return int64(binary.BigEndian.Uint64(bits[:])), nil
	})
}

// RandomUUID generates a lowercase RFC 9562 version 4 UUID and records it as
// a side effect. Replay returns the recorded UUID. An uncommitted task can
// generate a different UUID on retry.
func RandomUUID(ctx Context) (string, error) {
	return sideEffect(ctx, workflowcontext.Caller(), func() (string, error) {
		var id [16]byte
		rand.Read(id[:])
		id[6] = id[6]&0x0f | 0x40
		id[8] = id[8]&0x3f | 0x80
		return fmt.Sprintf("%x-%x-%x-%x-%x", id[:4], id[4:6], id[6:8], id[8:10], id[10:]), nil
	})
}
