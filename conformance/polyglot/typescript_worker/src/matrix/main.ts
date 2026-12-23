// The TypeScript side of the shared update, timer, saga, child-workflow and
// activity-recovery matrices, with the npm release ../../package.json pins.
// POLYGLOT_TYPESCRIPT_MODE selects the role.

import { Worker, type WorkerOptions } from '@durable-workflow/sdk';
import { connection, queues, required, sdkPin, setting } from '../shared.ts';
import { activityRecoveryWorker } from './activity-recovery.ts';
import { childWorkflows } from './children.ts';
import { sagaActivities, sagaWorkflows } from './sagas.ts';
import { timerWorkflows } from './timers.ts';
import { updateViewsWorkflow } from './update-views.ts';
import { runUpdateClient, updatesWorkflow } from './updates.ts';

async function runWorker(options: Pick<WorkerOptions, 'taskQueue' | 'workerId' | 'workflows' | 'activities'>): Promise<void> {
  const shutdown = new AbortController();
  process.once('SIGTERM', () => shutdown.abort());
  process.once('SIGINT', () => shutdown.abort());
  const worker = new Worker({
    ...connection,
    workerId: `typescript-matrix-${mode}-${setting('HOSTNAME', 'local')}`,
    ...options,
    pollTimeoutSeconds: 3,
  });
  console.error(`typescript matrix ${mode} worker starting: queue=${worker.taskQueue} sdk=${sdkPin().version}`);
  await worker.run({ signal: shutdown.signal });
}

const mode = setting('POLYGLOT_TYPESCRIPT_MODE', 'workflow');
switch (mode) {
  case 'workflow':
    await runWorker({ taskQueue: queues.typescriptWorkflow, workflows: [...childWorkflows, ...timerWorkflows, updatesWorkflow, updateViewsWorkflow] });
    break;
  case 'saga':
    await runWorker({ taskQueue: required('DURABLE_WORKFLOW_TASK_QUEUE'), workflows: sagaWorkflows, activities: sagaActivities });
    break;
  case 'activity-recovery':
    await runWorker(activityRecoveryWorker());
    break;
  case 'update-client':
    await runUpdateClient(process.argv.slice(2));
    break;
  default:
    throw new Error(`unknown POLYGLOT_TYPESCRIPT_MODE ${JSON.stringify(mode)}`);
}
