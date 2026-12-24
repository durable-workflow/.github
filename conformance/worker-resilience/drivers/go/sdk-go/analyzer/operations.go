package analyzer

import (
	"go/types"
	"slices"
)

type ioRule struct {
	functions []string
	message   string
}

var externalIO = map[string]ioRule{
	"os": {
		functions: []string{"Open", "OpenFile", "Create", "CreateTemp", "ReadFile", "ReadDir", "WriteFile", "Remove", "RemoveAll",
			"Rename", "Mkdir", "MkdirAll", "MkdirTemp", "Stat", "Lstat", "Readlink", "Chdir", "Setenv", "Unsetenv", "Clearenv"},
		message: "move filesystem and process I/O into an activity",
	},
	"net": {
		functions: []string{"Dial", "DialContext", "DialTimeout", "Listen", "ListenPacket", "LookupHost", "LookupIP", "LookupIPAddr", "LookupNetIP"},
		message:   "move network I/O into an activity",
	},
	"net/http": {
		functions: []string{"Do", "Get", "Head", "Post", "PostForm", "ListenAndServe", "ListenAndServeTLS", "Serve", "ServeTLS", "RoundTrip"},
		message:   "move HTTP I/O into an activity",
	},
	"database/sql": {
		functions: []string{"Begin", "BeginTx", "Exec", "ExecContext", "Ping", "PingContext", "Query", "QueryContext", "QueryRow", "QueryRowContext"},
		message:   "move database I/O into an activity",
	},
}

func callDiagnostic(callee *types.Func, mode executionMode) string {
	path, name := functionPath(callee), callee.Name()
	if rule, ok := externalIO[path]; ok && slices.Contains(rule.functions, name) {
		return rule.message
	}
	switch path {
	case workflowPackage:
		return workflowOperation(callee, mode)
	case "time":
		if callee.Signature().Recv() == nil {
			return clockOperation(name, mode)
		}
	case "context":
		switch name {
		case "WithTimeout", "WithTimeoutCause", "WithDeadline", "WithDeadlineCause":
			return "wall-clock context deadlines can change during workflow replay"
		}
	case "crypto/rand", "math/rand", "math/rand/v2":
		if mode != recordedObservation && callee.Signature().Recv() == nil && randomFunction(name) {
			return "capture randomness with workflow.SideEffect"
		}
	case "os":
		switch name {
		case "Exit":
			return "os.Exit terminates the worker process. Return a workflow error"
		case "Getenv", "LookupEnv", "Environ", "Getwd":
			if mode != recordedObservation {
				return "pass configuration as workflow input or capture the observation with workflow.SideEffect"
			}
		}
	case "runtime":
		if name == "Goexit" {
			return "runtime.Goexit terminates the workflow goroutine. Return a workflow error"
		}
	}
	return ""
}

func clockOperation(name string, mode executionMode) string {
	switch name {
	case "Now", "Since", "Until":
		if mode != recordedObservation {
			return "time." + name + " reads the wall clock. Use the workflow clock"
		}
	case "Sleep", "After", "AfterFunc", "NewTimer", "NewTicker", "Tick":
		return "time." + name + " uses wall-clock time. Use a durable workflow timer"
	}
	return ""
}

func workflowOperation(callee *types.Func, mode executionMode) string {
	switch callee.Name() {
	case "All", "AwaitCondition", "AwaitSignal", "CallActivity", "CallActivityWithOptions", "CallChildWorkflow",
		"CallChildWorkflowWithOptions", "ContinueAsNew", "DeprecatePatch", "Parallel", "Patched", "RandomInt64", "RandomUUID",
		"Select", "SideEffect", "Sleep":
	case "Get":
		receiver := callee.Origin().Signature().Recv()
		if receiver == nil {
			return ""
		}
		pointer, ok := receiver.Type().(*types.Pointer)
		if !ok {
			return ""
		}
		future, ok := pointer.Elem().(*types.Named)
		if !ok || future.Obj().Name() != "Future" {
			return ""
		}
	default:
		return ""
	}
	switch mode {
	case readOnlyBody:
		return "durable workflow operations are unavailable in read-only handlers and condition predicates"
	case recordedObservation:
		return "durable workflow operations are unavailable in a SideEffect callback"
	}
	return ""
}

func randomFunction(name string) bool {
	switch name {
	case "ExpFloat64", "Float32", "Float64", "Int", "Int31", "Int31n", "Int32", "Int32N", "Int63", "Int63n", "Int64", "Int64N",
		"IntN", "Intn", "NormFloat64", "Perm", "Prime", "Read", "Seed", "Shuffle", "Text", "Uint", "Uint32", "Uint32N", "Uint64", "Uint64N", "UintN":
		return true
	}
	return false
}
