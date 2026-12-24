package worker

import (
	"bytes"
	"cmp"
	"encoding/json"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"

	"go.durable-workflow.com/sdk/avro"
	"go.durable-workflow.com/sdk/internal/workflowcontext"
)

// ChangedArgumentsMode is what a running worker does when a replay gives a
// recorded activity or local activity other arguments than history has. See
// Config.ChangedArguments.
type ChangedArgumentsMode string

const (
	// ChangedArgumentsBlock fails the workflow task with the reason
	// activity_identity_mismatch, so the Server holds the run until it is
	// repaired. It is the default.
	ChangedArgumentsBlock ChangedArgumentsMode = "block"
	// ChangedArgumentsWarn logs a warning once for each step of a run. The
	// run goes on with the recorded result.
	ChangedArgumentsWarn ChangedArgumentsMode = "warn"
	// ChangedArgumentsOff doesn't compare the arguments.
	ChangedArgumentsOff ChangedArgumentsMode = "off"
)

const (
	shownDifferences    = 5
	shownValueLength    = 120
	rememberedArguments = 10_000
)

// argumentCheck is what one replay does about changed arguments. A nil check
// blocks and shows no values.
type argumentCheck struct {
	mode ChangedArgumentsMode
	// test marks an offline replay: its error shows the values, and arguments
	// that it can't read are not compared.
	test        bool
	accepted    []string
	notCompared func(step string)
	logger      *slog.Logger
	warned      *warnedArguments
}

func (check *argumentCheck) off() bool {
	return check != nil && check.mode == ChangedArgumentsOff
}

func (check *argumentCheck) skip(step string) {
	if check != nil && check.notCompared != nil {
		check.notCompared(step)
	}
}

// warnedArguments remembers the steps that were named, because a run is
// replayed many times. It forgets the oldest ones.
type warnedArguments struct {
	mu    sync.Mutex
	known map[string]struct{}
	order []string
}

func (warned *warnedArguments) first(step string) bool {
	warned.mu.Lock()
	defer warned.mu.Unlock()
	if _, found := warned.known[step]; found {
		return false
	}
	if warned.known == nil {
		warned.known = map[string]struct{}{}
	}
	if len(warned.order) == rememberedArguments {
		delete(warned.known, warned.order[0])
		warned.order = warned.order[1:]
	}
	warned.known[step] = struct{}{}
	warned.order = append(warned.order, step)
	return true
}

// argumentDifference is one place at which two decoded values differ. A nil
// value is an element that one of two lists doesn't have.
type argumentDifference struct {
	path              string
	recorded, current *avro.Value
}

// argumentDifferences compares a step's arguments by the rules that all SDKs
// share (durable-workflow/.github#879): the order of map keys doesn't matter,
// a null member equals a missing one, and numbers are equal when their exact
// values are.
func argumentDifferences(recorded, current avro.Value, path string) []argumentDifference {
	if equal, numbers := equalNumbers(recorded, current); numbers {
		if equal {
			return nil
		}
		return []argumentDifference{{path, &recorded, &current}}
	}
	if recorded.Kind() != current.Kind() {
		return []argumentDifference{{path, &recorded, &current}}
	}
	var found []argumentDifference
	switch recorded.Kind() {
	case avro.KindMap:
		left, _ := recorded.Entries()
		right, _ := current.Entries()
		keys := make([]string, 0, len(left))
		for _, entry := range slices.Concat(left, right) {
			keys = append(keys, entry.Key)
		}
		slices.Sort(keys)
		for _, key := range slices.Compact(keys) {
			// A missing member is the zero Value, which is null.
			old, _ := recorded.Lookup(key)
			now, _ := current.Lookup(key)
			found = append(found, argumentDifferences(old, now, path+argumentStep(key))...)
		}
	case avro.KindArray:
		left, _ := recorded.Items()
		right, _ := current.Items()
		for index := range max(len(left), len(right)) {
			here := path + "[" + strconv.Itoa(index) + "]"
			switch {
			case index >= len(right):
				found = append(found, argumentDifference{here, &left[index], nil})
			case index >= len(left):
				found = append(found, argumentDifference{here, nil, &right[index]})
			default:
				found = append(found, argumentDifferences(left[index], right[index], here)...)
			}
		}
	default:
		if !recorded.Equal(current) {
			found = append(found, argumentDifference{path, &recorded, &current})
		}
	}
	return found
}

// equalNumbers compares two numbers by their exact values. It reports false
// when one of them isn't a number.
func equalNumbers(left, right avro.Value) (equal, numbers bool) {
	first, isLong := left.AsLong()
	second, otherLong := right.AsLong()
	double, isDouble := left.AsDouble()
	other, otherDouble := right.AsDouble()
	switch {
	case isLong && otherLong:
		return first == second, true
	case isDouble && otherDouble:
		return double == other, true
	case isLong && otherDouble:
		return sameNumber(first, other), true
	case isDouble && otherLong:
		return sameNumber(second, double), true
	default:
		return false, false
	}
}

func sameNumber(long int64, double float64) bool {
	const limit = 1 << 63
	return double >= -limit && double < limit && float64(int64(double)) == double && int64(double) == long
}

var plainArgumentKey = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

func argumentStep(key string) string {
	if plainArgumentKey.MatchString(key) {
		return "." + key
	}
	return "[" + argumentJSON(key) + "]"
}

func argumentJSON(value any) string {
	var text bytes.Buffer
	encoder := json.NewEncoder(&text)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(value); err != nil {
		return fmt.Sprint(value)
	}
	return strings.TrimSuffix(text.String(), "\n")
}

func shownArgument(value *avro.Value) string {
	if value == nil {
		return "nothing"
	}
	text := []rune(argumentJSON(value.Interface()))
	if len(text) > shownValueLength {
		return string(text[:shownValueLength]) + "…"
	}
	return string(text)
}

// argumentPaths names the places that differ, without any value.
func argumentPaths(found []argumentDifference) string {
	var paths []string
	for _, difference := range found[:min(len(found), shownDifferences)] {
		paths = append(paths, difference.path)
	}
	text := strings.Join(paths, ", ")
	if more := len(found) - shownDifferences; more > 0 {
		text += fmt.Sprintf(" and %d more", more)
	}
	return text
}

func argumentValues(found []argumentDifference) string {
	var text strings.Builder
	for _, difference := range found[:min(len(found), shownDifferences)] {
		fmt.Fprintf(&text, "  %s: %s -> %s\n", difference.path, shownArgument(difference.recorded), shownArgument(difference.current))
	}
	if more := len(found) - shownDifferences; more > 0 {
		fmt.Fprintf(&text, "  and %d more\n", more)
	}
	return text.String()
}

func argumentStepName(kind, name string, sequence int) string {
	return fmt.Sprintf("%s %q (step %d)", kind, name, sequence)
}

// checkArguments compares an activity's arguments with its recorded ones. kind
// is "activity" or "local activity". It returns the replay's fault when the
// change ends the replay.
func (r *workflowReplay) checkArguments(activity *activityStep, kind string, sequence int, arguments string, source workflowcontext.Source) error {
	check := r.reader.arguments
	if activity.reused || check.off() || (check != nil && slices.Contains(check.accepted, activity.name)) {
		return nil
	}
	step := argumentStepName(kind, activity.name, sequence)
	recorded := activity.recordedArguments
	if recorded == nil {
		if !activity.argumentsUnread && activity.inlineArguments == arguments {
			return nil
		}
		value, err := r.reader.codec.DecodeOptions.DecodeBlob(activity.inlineArguments)
		if activity.argumentsUnread || err != nil {
			check.skip(step)
			return nil
		}
		recorded = &value
	}
	current, err := r.reader.codec.DecodeOptions.DecodeBlob(arguments)
	if err != nil {
		r.fault = fmt.Errorf("read the arguments of %s: %w", step, err)
		return r.fault
	}
	found := argumentDifferences(*recorded, current, "")
	if len(found) == 0 {
		return nil
	}
	if check != nil && check.mode == ChangedArgumentsWarn {
		if check.logger != nil && !r.observing && check.warned.first(r.identity.RunID+"\x00"+strconv.Itoa(sequence)) {
			check.logger.Warn("The workflow changed the arguments of a recorded step; the run goes on with the recorded result",
				"workflow_id", r.identity.WorkflowID, "run_id", r.identity.RunID, "step", step, "changed_at", argumentPaths(found))
		}
		return nil
	}
	r.fault = shapeMismatch(sequence, kind, kind, "activity_identity_mismatch", check.changed(step, activity.name, found), source)
	return r.fault
}

// changed describes a step's changed arguments. Only a replay test shows
// their values.
func (check *argumentCheck) changed(step, name string, found []argumentDifference) string {
	if check != nil && check.test {
		return fmt.Sprintf("The arguments of %s differ from the recorded ones (recorded -> now):\n%s"+
			"A renamed input field that is read as empty looks like this. If you changed the arguments on purpose, "+
			"accept it: worker.ReplayOptions{AcceptChangedArguments: []string{%q}}", step, argumentValues(found), name)
	}
	return fmt.Sprintf("The arguments of %s differ from the recorded ones at %s. "+
		"Deploy workflow code that passes the recorded arguments, and then repair the run", step, argumentPaths(found))
}

func (mode ChangedArgumentsMode) valid() bool {
	return slices.Contains([]ChangedArgumentsMode{ChangedArgumentsBlock, ChangedArgumentsWarn, ChangedArgumentsOff}, cmp.Or(mode, ChangedArgumentsBlock))
}
