package worker

import (
	"bytes"
	"container/list"
	"encoding/json"
	"slices"
	"sync"
	"time"

	"go.durable-workflow.com/sdk/avro"
)

// Sticky execution (Native sticky_execution and sticky_history_suffix v1,
// server#1017). A worker that opts in keeps each run's decoded history
// through the last sequence it replayed, and reports that boundary with the
// task's completion. Native then sends the run's next task to the same
// worker with only the events after the boundary. The worker joins its
// cached prefix to that suffix and replays the whole history from the
// start, exactly as it replays a cold claim. No workflow goroutine or state
// survives between tasks: the cache saves fetching and decoding history,
// not replay.
const (
	stickyCapability       = "sticky_execution"
	stickySuffixCapability = "sticky_history_suffix"
	stickyProtocolFloor    = "1.18"

	// Native's default_cache_capacity and default_ttl_seconds.
	defaultStickyCacheSize = 100
	stickyCacheTTL         = 300 * time.Second
	// The retained history of all runs, as the Python and Rust workers bound
	// it. A run whose history alone is larger isn't cached.
	stickyCacheMaxBytes = 16 << 20
	// A rough per-event cost beyond its strings and payload.
	stickyEventOverhead = 96

	stickyHitExpected    = "sticky_hit_expected"
	stickyForcedCold     = "forced_cold_replay"
	stickyOutcomeHit     = "hit"
	stickyOutcomeMiss    = "miss"
	stickyOutcomeEvicted = "eviction"
	stickyOutcomeForced  = "forced_cold_replay"
)

// stickyKey is Native's cache_key_fields: workflow ID, run ID and build ID.
// The build ID is the registration's, or its SDK version without one, as
// Native checks a completion's claim.
type stickyKey struct {
	workflowID string
	runID      string
	buildID    string
}

func (key stickyKey) valid() bool {
	return key.workflowID != "" && key.runID != "" && key.buildID != ""
}

type stickyEntry struct {
	key     stickyKey
	events  []historyEvent
	bytes   int
	expires time.Time
}

// stickyCounts are the cumulative counters a completion reports to Native
// in sticky_cache.metrics.
type stickyCounts struct {
	Hit              int64 `json:"hit"`
	Miss             int64 `json:"miss"`
	Eviction         int64 `json:"eviction"`
	ForcedColdReplay int64 `json:"forced_cold_replay"`
}

// stickyNote is one cache observation for metrics and debug logs. It is
// emitted after the cache's lock is released.
type stickyNote struct {
	outcome string
	reason  string
	key     stickyKey
}

// stickyHistoryCache is a bounded, process-local LRU of run histories. Every
// entry holds a complete history, sequences 1 through n without gaps. The
// worker hands it a private copy, and every read returns a new copy, so
// neither replay nor a later task can change what is kept.
type stickyHistoryCache struct {
	mu       sync.Mutex
	capacity int
	maxBytes int
	ttl      time.Duration
	now      func() time.Time
	order    *list.List // of *stickyEntry, most recently used first
	entries  map[stickyKey]*list.Element
	bytes    int
	counts   stickyCounts
	observe  func(stickyNote)
}

func newStickyHistoryCache(capacity int, observe func(stickyNote)) *stickyHistoryCache {
	return &stickyHistoryCache{
		capacity: capacity, maxBytes: stickyCacheMaxBytes, ttl: stickyCacheTTL, now: time.Now,
		order: list.New(), entries: make(map[stickyKey]*list.Element), observe: observe,
	}
}

func (c *stickyHistoryCache) emit(notes []stickyNote) {
	if c.observe == nil {
		return
	}
	for _, note := range notes {
		c.observe(note)
	}
}

// remove drops an entry and notes the eviction with its reason.
func (c *stickyHistoryCache) remove(element *list.Element, reason string, notes []stickyNote) []stickyNote {
	entry := element.Value.(*stickyEntry)
	c.order.Remove(element)
	delete(c.entries, entry.key)
	c.bytes -= entry.bytes
	c.counts.Eviction++
	return append(notes, stickyNote{outcome: stickyOutcomeEvicted, reason: reason, key: entry.key})
}

func (c *stickyHistoryCache) expire(now time.Time, notes []stickyNote) []stickyNote {
	for element := c.order.Back(); element != nil; {
		previous := element.Prev()
		if !now.Before(element.Value.(*stickyEntry).expires) {
			notes = c.remove(element, "expired", notes)
		}
		element = previous
	}
	return notes
}

// take returns a private copy of the run's history when the cached history
// ends at exactly after. An entry that ends anywhere else can't continue the
// claim's suffix, so it is dropped. The empty reason means a usable prefix.
func (c *stickyHistoryCache) take(key stickyKey, after int) ([]historyEvent, string) {
	c.mu.Lock()
	notes := c.expire(c.now(), nil)
	element, found := c.entries[key]
	var events []historyEvent
	reason := ""
	switch {
	case !found:
		reason = "not_cached"
	case len(element.Value.(*stickyEntry).events) != after:
		reason = "boundary_mismatch"
		notes = c.remove(element, reason, notes)
	default:
		c.order.MoveToFront(element)
		events = cloneHistoryEvents(element.Value.(*stickyEntry).events)
	}
	c.mu.Unlock()
	c.emit(notes)
	return events, reason
}

// remember keeps a complete history for the run, replacing any earlier
// entry, and evicts the least recently used entries past the bounds. It
// reports false, keeping nothing for the run, when the history is not
// complete or alone exceeds the byte bound. The cache takes ownership of
// events: the caller passes a copy no one else holds.
func (c *stickyHistoryCache) remember(key stickyKey, events []historyEvent) bool {
	size, complete := stickyHistorySize(events)
	c.mu.Lock()
	now := c.now()
	notes := c.expire(now, nil)
	if element, found := c.entries[key]; found {
		// The run's newer history replaces the older without an eviction.
		entry := element.Value.(*stickyEntry)
		c.order.Remove(element)
		delete(c.entries, key)
		c.bytes -= entry.bytes
	}
	kept := c.capacity > 0 && key.valid() && complete && size <= c.maxBytes
	if kept {
		for c.order.Len() >= c.capacity || c.bytes > c.maxBytes-size {
			reason := "capacity"
			if c.order.Len() < c.capacity {
				reason = "history_bytes"
			}
			notes = c.remove(c.order.Back(), reason, notes)
		}
		entry := &stickyEntry{key: key, events: events, bytes: size, expires: now.Add(c.ttl)}
		c.entries[key] = c.order.PushFront(entry)
		c.bytes += size
	}
	c.mu.Unlock()
	c.emit(notes)
	return kept
}

// evict drops the run's entry, if any, for the reason given.
func (c *stickyHistoryCache) evict(key stickyKey, reason string) {
	c.mu.Lock()
	var notes []stickyNote
	if element, found := c.entries[key]; found {
		notes = c.remove(element, reason, nil)
	}
	c.mu.Unlock()
	c.emit(notes)
}

// clear drops every entry, as a stopping worker does.
func (c *stickyHistoryCache) clear(reason string) {
	c.mu.Lock()
	var notes []stickyNote
	for element := c.order.Back(); element != nil; element = c.order.Back() {
		notes = c.remove(element, reason, notes)
	}
	c.mu.Unlock()
	c.emit(notes)
}

// replayed counts one claim's history read: a hit used the cached prefix,
// anything else is a miss. forced marks a miss the Server or the cache
// turned into a cold replay of a run this worker had claimed.
func (c *stickyHistoryCache) replayed(key stickyKey, hit, forced bool, reason string) {
	c.mu.Lock()
	var notes []stickyNote
	if hit {
		c.counts.Hit++
		notes = append(notes, stickyNote{outcome: stickyOutcomeHit, key: key})
	} else {
		c.counts.Miss++
		notes = append(notes, stickyNote{outcome: stickyOutcomeMiss, reason: reason, key: key})
	}
	if forced {
		c.counts.ForcedColdReplay++
		notes = append(notes, stickyNote{outcome: stickyOutcomeForced, reason: reason, key: key})
	}
	c.mu.Unlock()
	c.emit(notes)
}

func (c *stickyHistoryCache) snapshot() (counts stickyCounts, entries, bytes int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.counts, c.order.Len(), c.bytes
}

// stickyHistorySize estimates the retained bytes of a history and reports
// whether it is complete: sequences 1 through n with no gap.
func stickyHistorySize(events []historyEvent) (int, bool) {
	if len(events) == 0 {
		return 0, false
	}
	size := 0
	for index, event := range events {
		if event.Sequence != index+1 {
			return 0, false
		}
		size += stickyEventOverhead + len(event.ID) + len(event.TaskID) + len(event.CommandID) +
			len(event.Kind) + len(event.Payload)
	}
	return size, true
}

// cloneHistoryEvents copies events and their raw JSON, so a holder can't
// change another's copy.
func cloneHistoryEvents(events []historyEvent) []historyEvent {
	cloned := slices.Clone(events)
	for index := range cloned {
		cloned[index].TaskID = bytes.Clone(cloned[index].TaskID)
		cloned[index].Payload = bytes.Clone(cloned[index].Payload)
	}
	return cloned
}

// stickyClaim is a completion's sticky_cache member. Native records the
// worker's affinity for the run until ttl_seconds pass, and with
// history_last_sequence sends the run's next task as the events after it.
type stickyClaim struct {
	WorkerID     string       `json:"worker_id"`
	WorkflowID   string       `json:"workflow_id"`
	RunID        string       `json:"run_id"`
	BuildID      string       `json:"build_id"`
	TTLSeconds   int          `json:"ttl_seconds"`
	LastSequence int          `json:"history_last_sequence"`
	Metrics      stickyCounts `json:"metrics"`
}

// stickySnapshot is a claim's complete history as the worker loaded it,
// which its completion keeps in the cache.
type stickySnapshot struct {
	key    stickyKey
	events []historyEvent
	// closed records that the completion closed the run.
	closed bool
}

// stickyRunClosed reports Native's terminal run statuses, which keep no
// affinity.
func stickyRunClosed(status string) bool {
	switch status {
	case "completed", "failed", "cancelled", "terminated", "continued":
		return true
	}
	return false
}

// stickyClosesRun reports a command that ends the run.
func stickyClosesRun(commands []workflowCommand) bool {
	return slices.ContainsFunc(commands, func(command workflowCommand) bool {
		switch command.Type {
		case "complete_workflow", "fail_workflow", "continue_as_new":
			return true
		}
		return false
	})
}

// sameSignalReceiptIgnoringLateSequence reports whether two reads of one
// SignalReceived event differ only by workflow_sequence on the later read.
// Native adds that member when it presents the event, from the signal's
// record, once the signal has been applied (store.rs
// with_signal_sequences_at). A copy kept from before the signal was applied
// lacks it. The Go worker does not read the member.
func sameSignalReceiptIgnoringLateSequence(before, after historyEvent, decode avro.DecodeOptions) bool {
	if before.Kind != "SignalReceived" || after.Kind != "SignalReceived" {
		return false
	}
	var earlier, later map[string]json.RawMessage
	if json.Unmarshal(before.Payload, &earlier) != nil || json.Unmarshal(after.Payload, &later) != nil {
		return false
	}
	if _, present := earlier["workflow_sequence"]; present {
		return false
	}
	delete(later, "workflow_sequence")
	if len(earlier) != len(later) {
		return false
	}
	for name, value := range earlier {
		other, found := later[name]
		if !found || !sameHistoryPayload(value, other, decode) {
			return false
		}
	}
	return true
}
