// Package workflow is what workflow code uses: steps, waits, groups and
// cancellation.
//
// A workflow is a Go function that takes a [Context] and an input struct. The
// Server records each step it takes. When a worker restarts, the function runs
// again from the start and gets the recorded results, so it must take the same
// steps each time. Use [Context.Now] and [SideEffect] instead of the clock and
// random values, and put everything else that touches the outside world into an
// activity.
//
// # Steps
//
//   - [CallActivity] runs an activity and waits for it. [ActivityOptions] sets
//     its queue, deadlines and retries.
//   - [CallLocalActivity] runs a short activity inside the workflow's worker.
//   - [CallChildWorkflow] starts another workflow and waits for it.
//   - [Sleep] waits for a time.
//   - [AwaitSignal] waits for the next input of a signal, and [AwaitCondition]
//     until something in the workflow's state is true.
//
// An activity that fails runs again, with growing waits, until it succeeds. Its
// error reaches the workflow only if it's final: the activity returns a
// [durableworkflow.ApplicationError] with NonRetryable, or an
// [ActivityRetryPolicy] limits the attempts. A step that must not run twice
// needs MaxAttempts: 1.
//
// Return an error of a step right away, or handle it. A failed activity gives a
// [durableworkflow.ActivityError], and a failed child a
// [durableworkflow.ChildWorkflowError].
//
// # Several steps at once
//
// [Parallel] runs branches, each with one step, and returns their results in
// order. [ParallelOptions] says what happens when one of them fails, and
// [ParallelSettled] returns every result and every error.
//
// The Prepare functions, such as [PrepareActivity] and [PrepareTimer], return a
// [Future]: a step that hasn't started. [Future.Get] starts it and waits, and
// [All] does so for several at once.
//
// # The first of two
//
// [Select] starts two futures and waits for the first one to finish. It lists
// the pairs it accepts. If one of the two is already decided, because its signal
// has arrived or its condition is true, it wins at once and nothing starts. If a
// step has to run in any case, call it after Select.
//
// # Cancellation
//
// When a run is asked to stop, the step it waits for returns a
// [CancellationError]. Clean up, then return the error. With
// [WithCancellationScope] you can cancel some steps and go on with others.
//
// Put the cleanup after a scope, also [Saga.Compensate], into a second scope with
// Shielded set, as in the example of [WithCancellationScope]. When the run is
// cancelled inside the first scope, the next step outside gets the run's own
// cancellation. Without the shield, that is the first step of the cleanup, which
// then never starts.
//
// # Tests
//
// [go.durable-workflow.com/sdk/worker.RunWorkflowInProcess] runs a workflow
// without a Server, and its waits take no time. The examples on this page use
// it.
package workflow
