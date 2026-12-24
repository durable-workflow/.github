package worker

import (
	"fmt"
	"strconv"
	"strings"
)

// minimumServerVersion is the oldest Server that this SDK works with. The
// worker checks it once, when it starts, and then uses everything that this
// Server has.
const minimumServerVersion = "3.77.0"

// checkServerVersion returns an error when the Server is too old. A Server
// built from source calls itself 0.0.0 and passes.
func checkServerVersion(endpoint, version string) error {
	needed, _ := releaseNumbers(minimumServerVersion)
	found, ok := releaseNumbers(version)
	if !ok {
		return fmt.Errorf("this SDK needs Durable Workflow Server %s or later, and the Server at %s didn't say which version it is", minimumServerVersion, endpoint)
	}
	if found == [3]int{} {
		return nil
	}
	for i := range found {
		if found[i] > needed[i] {
			return nil
		}
		if found[i] < needed[i] {
			return fmt.Errorf("this SDK needs Durable Workflow Server %s or later, and the Server at %s is %s", minimumServerVersion, endpoint, version)
		}
	}
	return nil
}

// releaseNumbers reads the three numbers of a release version. What follows
// them, such as "-rc.1", doesn't count.
func releaseNumbers(version string) (numbers [3]int, ok bool) {
	version, _, _ = strings.Cut(version, "+")
	version, _, _ = strings.Cut(version, "-")
	parts := strings.Split(version, ".")
	if len(parts) != len(numbers) {
		return numbers, false
	}
	for i, part := range parts {
		number, err := strconv.Atoi(part)
		if err != nil || number < 0 {
			return numbers, false
		}
		numbers[i] = number
	}
	return numbers, true
}
