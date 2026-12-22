// The TypeScript worker for the worker resilience check. See ../../README.md
// for what each driver has to do.
import { setTimeout as sleep } from 'node:timers/promises';

import { implementActivity, Worker } from '@durable-workflow/sdk/worker';
import { CancelledError, defineActivity, defineWorkflow } from '@durable-workflow/sdk/workflow';

const work = defineActivity('resilience.work');

const run = defineWorkflow('resilience.run', async (ctx, plan) => {
  switch (plan.mode) {
    case 'activity':
      return await ctx.activity(
        defineActivity('resilience.work', {
          ...(plan.start_to_close && { startToCloseTimeout: plan.start_to_close }),
          ...(plan.heartbeat_timeout && { heartbeatTimeout: plan.heartbeat_timeout }),
        }),
        plan,
      );
    case 'local':
      return await ctx.localActivity(work, plan);
    case 'cleanup':
      try {
        await ctx.sleep(3600);
      } catch (failure) {
        if (failure instanceof CancelledError) await ctx.cancellationShield(() => ctx.activity(work, plan));
        throw failure;
      }
  }
  return 'done';
});

const stop = new AbortController();
process.once('SIGTERM', () => stop.abort());

await new Worker({
  endpoint: process.env.SERVER_URL,
  token: process.env.TOKEN,
  taskQueue: process.env.TASK_QUEUE,
  workerId: process.env.WORKER_ID,
  workflows: [run],
  activities: [
    implementActivity(work, async (ctx, plan) => {
      console.log('activity starts');
      if (plan.heartbeat) await ctx.heartbeat({ message: 'working' });
      await sleep(plan.seconds * 1000);
      console.log('activity ends');
      return 'done';
    }),
  ],
  logger: console,
  ...(process.env.REFUSED_LIMIT_SECONDS && { refusedTokenTimeout: Number(process.env.REFUSED_LIMIT_SECONDS) }),
  ...(process.env.SHUTDOWN_SECONDS && { activityShutdownGraceMs: 1000 * Number(process.env.SHUTDOWN_SECONDS) }),
}).run({ signal: stop.signal });
