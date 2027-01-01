// The TypeScript worker for the worker resilience check. See ../../README.md
// for what each driver has to do.
import { setTimeout as sleep } from 'node:timers/promises';

import { ApplicationFailure } from '@durable-workflow/sdk';
import { Client } from '@durable-workflow/sdk/client';
import { implementActivity, Worker } from '@durable-workflow/sdk/worker';
import { CancelledError, defineActivity, defineQuery, defineSignal, defineUpdate, defineWorkflow } from '@durable-workflow/sdk/workflow';

const work = defineActivity('resilience.work');
const echo = defineActivity('resilience.echo');
const reserve = defineActivity('resilience.reserve');

const go = defineSignal('go');
const halt = defineSignal('halt');
const add = defineUpdate('add');
const state = defineQuery('state');
const received = defineQuery('received');
const check = defineUpdate('check');

const run = defineWorkflow('resilience.run', async (ctx, plan) => {
  ctx.setQueryHandler(state, () => 'done');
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
      break;
    case 'signal-wait':
      await ctx.activity(work, plan);
      await ctx.waitForSignal(go);
      return await ctx.activity(work, plan);
    case 'signal-race':
    case 'signal-race-first':
    case 'signal-race-twice': {
      let halted = false;
      ctx.setSignalHandler(halt, () => {
        halted = true;
      });
      if (plan.mode !== 'signal-race-first') {
        await ctx.activity(work, plan);
      }
      for (let races = plan.mode === 'signal-race-twice' ? 2 : 1; races > 0; races--) {
        await ctx.race({ late: ctx.sleep(60), halted: ctx.condition('halted', () => halted) });
      }
      return await ctx.activity(work, plan);
    }
    case 'signal-count': {
      let received = 0;
      ctx.setSignalHandler(go, () => {
        received += 1;
      });
      // This SDK can also leave a condition open and go on.
      const all = ctx.condition('all', () => received >= plan.signals);
      await ctx.race({ start: ctx.sleep(1), never: ctx.condition('never', () => false) });
      for (let steps = 10; steps > 0; steps--) {
        await ctx.activity(work, plan);
      }
      await all;
      break;
    }
    case 'changed-side-effect': {
      const items = await ctx.sideEffect(() => ['book']);
      items.push('pen');
      await ctx.sleep(5);
      if (items.join() !== 'book,pen') throw new Error(`the list holds ${items}`);
      break;
    }
    case 'failure-before-step': {
      const charge = ctx.activity(work, plan);
      await ctx.activity(reserve, plan);
      await charge;
      break;
    }
    case 'changed-argument': {
      const items = ['book'];
      const echoed = ctx.activity(echo, items);
      items.push('pen');
      const answer = await echoed;
      await ctx.sleep(5);
      if (answer.join() !== 'book') throw new Error(`the activity got ${answer}`);
      break;
    }
    case 'signal-false-in-race': {
      let halted = false;
      ctx.setSignalHandler(halt, () => {
        halted = true;
      });
      const limit = plan.start_to_close > 0 ? { timeout: plan.start_to_close } : {};
      await ctx.race({ late: ctx.sleep(plan.seconds), halted: ctx.condition('halted', () => halted, limit) });
      break;
    }
    case 'update-condition-in-race': {
      let added = false;
      ctx.setUpdateHandler(add, () => {
        added = true;
        return 1;
      });
      await ctx.race({ late: ctx.sleep(60), added: ctx.condition('added', () => added) });
      break;
    }
    case 'update-earlier-condition': {
      let added = 0;
      ctx.setUpdateHandler(add, () => {
        added += 1;
        return added;
      });
      const earlier = ctx.condition('earlier', () => added >= 1);
      void ctx.condition('later', () => added >= 2);
      await earlier;
      break;
    }
  }
  return 'done';
}, { signals: [go, halt], queries: [state], updates: [add] });

// Counts its signals. Once all are there, it starts a timer that shows in history how many it has seen.
const count = defineWorkflow('resilience.count', async (ctx, plan) => {
  let seen = 0;
  ctx.setSignalHandler(go, () => {
    seen += 1;
  });
  ctx.setQueryHandler(received, () => seen);
  ctx.setUpdateHandler(check, () => seen, {
    validator: (sent) => {
      if (seen !== sent.received) throw new ApplicationFailure(`the validator sees ${seen} signals`);
    },
  });
  await ctx.condition('all', () => seen >= plan.signals);
  await ctx.sleep(1000 + seen);
}, { signals: [go], queries: [received], updates: [check], updateValidators: [check] });

// Prints the sequence of each event that the client reads.
if (process.env.ROLE === 'history') {
  const client = new Client({ endpoint: process.env.SERVER_URL, token: process.env.TOKEN });
  const events = await client.handle(process.env.WORKFLOW_ID, process.env.RUN_ID).history();
  console.log('history', JSON.stringify(events.map((event) => event.sequence)));
  process.exit();
}

const stop = new AbortController();
process.once('SIGTERM', () => stop.abort());

await new Worker({
  endpoint: process.env.SERVER_URL,
  token: process.env.TOKEN,
  taskQueue: process.env.TASK_QUEUE,
  workerId: process.env.WORKER_ID,
  workflows: [run, count],
  activities: [
    implementActivity(work, async (ctx, plan) => {
      console.log('activity starts');
      if (plan.heartbeat) await ctx.heartbeat({ message: 'working' });
      await sleep(plan.seconds * 1000);
      console.log('activity ends');
      return 'done';
    }),
    implementActivity(reserve, async () => {
      throw ApplicationFailure.nonRetryable('sold out', 'SoldOut');
    }),
    implementActivity(echo, async (_ctx, items) => items),
  ],
  logger: console,
  ...(process.env.REFUSED_LIMIT_SECONDS && { refusedTokenTimeout: Number(process.env.REFUSED_LIMIT_SECONDS) }),
  ...(process.env.SHUTDOWN_SECONDS && { activityShutdownGraceMs: 1000 * Number(process.env.SHUTDOWN_SECONDS) }),
}).run({ signal: stop.signal });
