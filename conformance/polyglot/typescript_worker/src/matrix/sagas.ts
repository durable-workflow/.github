// The TypeScript side of the saga matrix (sagas/README.md): workflows that
// compensate with ctx.saga() in every runtime, and the TypeScript compensations.

import { setTimeout as delay } from 'node:timers/promises';
import {
  ActivityFailure, type ActivityContext, ApplicationFailure, defineActivity, defineSignal, defineWorkflow, implementActivity, withActivityOptions, type WorkflowContext,
} from '@durable-workflow/sdk';
import { type Fields, required, type Runtime } from '../shared.ts';

type Step = 'first' | 'second';
const steps: readonly Step[] = ['first', 'second'];
const compensationRuntimes: readonly Runtime[] = ['go', 'php', 'python', 'rust', 'typescript'];
const once = { retryPolicy: { maxAttempts: 1 } };
const recoverable = { startToCloseTimeout: 20, retryPolicy: { maxAttempts: 2, backoffSeconds: [1] } };

const restartSignal = defineSignal<[]>('sample-app.saga.restart-continue');
const decline = withActivityOptions(defineActivity<[], unknown>('sample-app.saga.decline'), once);

/** Go activity handlers take one input record. */
function compensationArguments(runtime: Runtime, marker: string, recoverEffect: boolean): unknown[] {
  if (runtime === 'go') {
    return [recoverEffect ? { marker, recover_effect: true } : { marker }];
  }
  return recoverEffect ? [marker, true] : [marker];
}

async function runSaga(ctx: WorkflowContext, runtime: Runtime, marker: string, scenario: string, restart: () => Promise<unknown>): Promise<Fields> {
  const saga = ctx.saga();
  try {
    for (const step of steps) {
      await ctx.activity(defineActivity<[string], unknown>(`sample-app.saga.reserve-${step}`), marker);
      const recoverEffect = scenario === 'recover-effect' && step === 'second';
      const undo = defineActivity<unknown[], unknown>(`sample-app.saga.${runtime}.undo-${step}`);
      saga.addCompensation(withActivityOptions(undo, recoverEffect ? recoverable : once), ...compensationArguments(runtime, marker, recoverEffect));
      if (step === 'first') {
        await restart();
      }
    }
    await ctx.activity(decline);
    return { unexpected_success: true };
  } catch (failure) {
    if (!(failure instanceof ActivityFailure)) {
      throw failure;
    }
    await saga.compensate(failure);
    return {
      status: 'compensated',
      workflow_runtime: 'typescript',
      compensation_runtime: runtime,
      marker,
      initiating_failure: failure.message,
    };
  }
}

export const sagaWorkflows = compensationRuntimes.flatMap((runtime) => [
  defineWorkflow(`sample-app.saga.typescript.compensate-${runtime}`, (ctx, marker: string, scenario: string = '') =>
    runSaga(ctx, runtime, marker, scenario, async () => undefined)),
  defineWorkflow(
    `sample-app.saga.typescript.restart-compensate-${runtime}`,
    (ctx, marker: string) => {
      let released = false;
      ctx.setSignalHandler(restartSignal, () => {
        released = true;
      });
      return runSaga(ctx, runtime, marker, '', async () => ctx.condition('saga-restart-continue', () => released));
    },
    { signals: [restartSignal] },
  ),
]);

/** Commits the effect once downstream. The first attempt then waits for the runner to kill this worker. */
async function recoverDownstreamEffect(ctx: ActivityContext, marker: string): Promise<void> {
  const response = await fetch(`${required('ACTIVITY_EFFECTS_URL')}/effects`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      operation_key: `${marker}:undo-second`,
      attempt_id: ctx.info.activityAttemptId,
      input: { operation: 'undo-second', marker },
    }),
    signal: AbortSignal.timeout(5_000),
  });
  if (!response.ok) {
    throw new ApplicationFailure(`The downstream ledger answered HTTP ${response.status}.`);
  }
  const receipt = (await response.json()) as { reused: boolean };
  if (receipt.reused !== (ctx.info.attemptNumber === 2)) {
    throw new ApplicationFailure('Unexpected downstream compensation receipt.');
  }
  if (ctx.info.attemptNumber === 1) {
    await delay(45_000);
    throw new ApplicationFailure('Fixture did not stop the first compensation worker.');
  }
}

async function undo(ctx: ActivityContext, step: Step, input: string | { marker: string; recover_effect?: boolean }, recover: boolean): Promise<Fields> {
  // A Go workflow sends one record.
  const [marker, recoverEffect] = typeof input === 'string' ? [input, recover] : [input.marker, input.recover_effect ?? false];
  if (step === 'second' && marker.startsWith('saga-fail-compensation-')) {
    throw new ApplicationFailure('planned undo-second compensation failure');
  }
  if (step === 'second' && recoverEffect) {
    await recoverDownstreamEffect(ctx, marker);
  }
  return { step, marker, runtime: 'typescript' };
}

export const sagaActivities = steps.map((step) =>
  implementActivity(
    `sample-app.saga.typescript.undo-${step}`,
    (ctx, input: string | { marker: string; recover_effect?: boolean }, recoverEffect: boolean = false) => undo(ctx, step, input, recoverEffect),
  ));
