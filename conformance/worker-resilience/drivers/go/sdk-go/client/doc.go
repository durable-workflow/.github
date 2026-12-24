// Package client starts workflows, talks to them and looks at their runs.
//
// # Start a workflow and get its result
//
// [New] makes a client, [Start] starts a workflow, and [Handle.Result] waits for
// what it returns. [StartOptions] sets the deadlines, the queue and what happens
// if the workflow ID is taken. [SelectWorkflow] gives a handle to a workflow that
// runs already.
//
// # Send something to a running workflow
//
//   - [Signal] sends an input and doesn't wait for the workflow.
//   - [StartUpdate] changes the workflow's state. [UpdateHandle.Result] waits for the
//     answer.
//   - [Query] reads the state and changes nothing.
//   - [SignalWithStart] starts the workflow if it isn't running.
//
// If a signal or an update must not arrive twice, give it a request ID with
// [PrepareSignal] or [PrepareUpdate]. You can save the prepared request and send
// it again from another process.
//
// # Stop a run
//
// [Handle.Cancel] asks the workflow to stop and lets it clean up.
// [Handle.Terminate] ends the run at once, without cleanup.
//
// # Look at runs
//
// [Handle.Describe] returns the state of a run, and [Handle.HistoryEvents] its
// history. [Client.ListWorkflows] finds runs. [Handle.Repair] wakes a run whose
// workflow task has failed, after you fixed the worker. [Handle.Archive] keeps a
// closed run when the retention time of its namespace ends.
//
// # Look at workers
//
// [Client.ListWorkers] and [Client.DescribeWorker] show which workers are
// registered and what they can run. [Client.DescribeTaskQueue] and
// [Client.ListTaskQueues] show how many tasks wait and how many workers take them.
//
// # When a request fails
//
// Every refused request returns an [Error]. Its Code names the reason, such as
// instance_not_found for an unknown workflow ID. If the Server is too old for a
// function, the code usually ends in _unavailable.
package client
