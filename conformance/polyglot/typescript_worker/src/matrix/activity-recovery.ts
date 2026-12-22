// The TypeScript side of the activity recovery suite (activities/README.md):
// a workflow that calls any runtime's activity with a retry policy and
// deadlines, and the activity that the runner interrupts.

import { access, rename, writeFile } from 'node:fs/promises';
import { basename, join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { type ActivityContext, ApplicationFailure, defineActivity, defineWorkflow, implementActivity } from '@durable-workflow/sdk';
import { type Fields, required, type Runtime, sdkPin, setting } from '../shared.ts';

type RecoveryRequest = Fields & { case_id: string; activity_runtime: Runtime; scenario: string };

const scenarios = ['retry', 'worker-loss', 'total-deadline', 'retry-exhaustion'];

function checkScenario(scenario: string): void {
  if (!scenarios.includes(scenario)) {
    throw new ApplicationFailure(`unsupported TypeScript recovery scenario ${JSON.stringify(scenario)}`);
  }
}

const recoveryWorkflow = defineWorkflow('sample-app.activity-recovery.typescript', async (ctx, request: RecoveryRequest) => {
  checkScenario(request.scenario);
  const totalDeadline = request.scenario === 'total-deadline';
  const work = defineActivity<[RecoveryRequest], Fields>(`sample-app.activity-recovery.${request.activity_runtime}.work`, {
    taskQueue: `activity-recovery-activity-${request.activity_runtime}`,
    startToCloseTimeout: totalDeadline ? 30 : 20,
    scheduleToCloseTimeout: totalDeadline ? 30 : 120,
    retryPolicy: { maxAttempts: 2, backoffSeconds: [2] },
  });
  return { workflow_runtime: 'typescript', activity: await ctx.activity(work, request) };
});

/** Waits for the runner's marker file, or rejects when the attempt is cancelled or loses its lease. */
async function waitForRelease(ctx: ActivityContext, marker: string): Promise<void> {
  for (;;) {
    try {
      await access(marker);
      return;
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') {
        throw error;
      }
    }
    await delay(25, undefined, { signal: ctx.signal });
  }
}

async function recover(ctx: ActivityContext, workerId: string, request: RecoveryRequest): Promise<Fields> {
  checkScenario(request.scenario);
  if (request.activity_runtime !== 'typescript' || request.case_id === '' || basename(request.case_id) !== request.case_id) {
    throw new ApplicationFailure('invalid TypeScript activity recovery request');
  }
  const attempt = ctx.info.attemptNumber;
  const receipt = {
    case_id: request.case_id,
    runtime: 'typescript',
    sdk_version: `durable-workflow-typescript/${sdkPin().version}`,
    pid: process.pid,
    task_id: ctx.info.taskId,
    activity_attempt_id: ctx.info.activityAttemptId,
    lease_owner: workerId,
    attempt_number: attempt,
  };
  const proof = join(required('ACTIVITY_RECOVERY_PROOF'), request.case_id);
  const path = `${proof}.attempt-${attempt}.json`;
  await writeFile(`${path}.pending`, JSON.stringify(receipt));
  await rename(`${path}.pending`, path);
  if (attempt === 1) {
    // In the worker-loss case the runner kills this process instead.
    await waitForRelease(ctx, `${proof}.first-release`);
    throw new ApplicationFailure('injected first-attempt failure');
  }
  await waitForRelease(ctx, `${proof}.release`);
  if (request.scenario === 'retry-exhaustion') {
    throw new ApplicationFailure('injected second-attempt failure');
  }
  return receipt;
}

/** The worker options for ACTIVITY_RECOVERY_MODE, `workflow` or `activity`. */
export function activityRecoveryWorker() {
  const mode = required('ACTIVITY_RECOVERY_MODE');
  if (mode !== 'workflow' && mode !== 'activity') {
    throw new Error(`unknown ACTIVITY_RECOVERY_MODE ${JSON.stringify(mode)}`);
  }
  const taskQueue = `activity-recovery-${mode}-typescript`;
  const workerId = `${taskQueue}-${setting('HOSTNAME', 'local')}`;
  const work = implementActivity('sample-app.activity-recovery.typescript.work', (ctx, request: RecoveryRequest) => recover(ctx, workerId, request));
  return { taskQueue, workerId, ...(mode === 'workflow' ? { workflows: [recoveryWorkflow] } : { activities: [work] }) };
}
