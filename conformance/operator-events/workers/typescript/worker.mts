// The TypeScript worker of the operator-event check: ordinary workflows, written as in the guides, with default settings.

import { appendFileSync } from 'node:fs';
import { setTimeout as sleep } from 'node:timers/promises';

import { ApplicationFailure } from '@durable-workflow/sdk';
import { implementActivity, Worker } from '@durable-workflow/sdk/worker';
import { CancelledError, defineActivity, defineSignal, defineUpdate, defineWorkflow } from '@durable-workflow/sdk/workflow';

type Step = { id: string; step: string; seconds: number };
type Plan = { id: string; queue: string; timer: number; seconds: number[]; open: boolean; packed: number[] };

const step = defineActivity<[step: Step], string>('shop.step');
const check = defineActivity<[step: Step], string>('shop.check');
const charge = defineActivity<[step: Step], string>('shop.charge');
const quote = defineActivity<[step: Step], string>('shop.quote');
const approve = defineSignal<[approval: { by: string }]>('approve');
const changeOrder = defineUpdate<[change: { text: string }], string>('change');
const item = defineSignal<[item: { number: number }]>('item');
const add = defineUpdate<[item: { number: number }], number>('add');
const close = defineSignal<[close: { by: string }]>('close');
const addNote = defineUpdate<[note: { text: string }], number>('add-note');

const work = (plan: Plan, name: string, number: number): Step => ({ id: plan.id, step: name, seconds: plan.seconds[number]! });

const order = defineWorkflow('shop.order', async (ctx, plan: Plan) => {
  await ctx.activity(step, work(plan, 'reserve', 0));
  await ctx.sleep(plan.timer);
  await ctx.localActivity(check, work(plan, 'check', 1));
  await ctx.activity(step, work(plan, 'ship', 2));
  return 'shipped';
});

const approval = defineWorkflow(
  'shop.approval',
  async (ctx, plan: Plan) => {
    const notes: string[] = [];
    ctx.setUpdateHandler(addNote, (note) => notes.push(note.text));
    await ctx.activity(step, work(plan, 'reserve', 0));
    const [approved] = await ctx.waitForSignal(approve);
    await ctx.activity(step, work(plan, 'ship', 1));
    return `${approved.by} ${notes.length}`;
  },
  { signals: [approve], updates: [addNote] },
);

const parcel = defineWorkflow('shop.parcel', async (ctx, plan: Plan) => {
  await ctx.activity(step, work(plan, 'pack', 0));
  await ctx.sleep(plan.timer);
  await ctx.activity(step, work(plan, 'ship', 1));
  return 'parcel';
});

const fulfil = defineWorkflow('shop.fulfil', async (ctx, plan: Plan) => {
  const child = (number: number) => {
    const id = `${plan.id}-${number}`;
    return { args: [{ ...plan, id }] as [Plan], workflowId: id, taskQueue: plan.queue, parentClosePolicy: 'terminate' as const };
  };
  const [first, second] = await ctx.all([
    ctx.child<[Plan], string>('shop.parcel', child(1)),
    (member) => member.child<[Plan], string>('shop.parcel', child(2)),
  ]);
  return `${first} ${second}`;
});

const trip = defineWorkflow('shop.trip', async (ctx, plan: Plan) => {
  return await ctx.saga().run(async (saga) => {
    await ctx.activity(step, work(plan, 'flight', 0));
    saga.addCompensation(step, work(plan, 'refund-flight', 1));
    await ctx.activity(step, work(plan, 'hotel', 2));
    saga.addCompensation(step, work(plan, 'refund-hotel', 3));
    await ctx.activity(charge, work(plan, 'charge', 4));
    return 'booked';
  });
});

const cancelled = defineWorkflow('shop.cancelled', async (ctx, plan: Plan) => {
  try {
    return await ctx.cancellationScope((scope) => scope.activity(step, work(plan, 'ship', 0)));
  } catch (error) {
    if (error instanceof CancelledError) {
      await ctx.cancellationShield(() => ctx.activity(step, work(plan, 'refund', 1)));
    }
    throw error;
  }
});

const quoted = defineWorkflow('shop.quoted', async (ctx, plan: Plan) => {
  try {
    await ctx.localActivity(quote, work(plan, 'quote', 0));
    return await ctx.activity(step, work(plan, 'ship', 2));
  } catch (error) {
    if (error instanceof CancelledError) {
      await ctx.cancellationShield(() => ctx.activity(step, work(plan, 'refund', 1)));
    }
    throw error;
  }
});

// Refunds with a long local activity.
const tidied = defineWorkflow('shop.tidied', async (ctx, plan: Plan) => {
  try {
    return await ctx.activity(step, work(plan, 'ship', 0));
  } catch (error) {
    if (error instanceof CancelledError) {
      await ctx.cancellationShield(() => ctx.localActivity(check, work(plan, 'refund', 1)));
    }
    throw error;
  }
});

const change = defineWorkflow(
  'shop.change',
  async (ctx, plan: Plan) => {
    let result = 'kept';
    let cancel: (() => void) | undefined;
    ctx.setUpdateHandler(changeOrder, () => {
      if (cancel === undefined) return 'too late';
      cancel();
      return 'asked';
    });
    try {
      await ctx.cancellationScope(async (scope) => {
        cancel = () => scope.cancel('the order has changed');
        await scope.activity(step, work(plan, 'old', 0));
        cancel = undefined;
      });
    } catch (error) {
      if (!(error instanceof CancelledError)) throw error;
      cancel = undefined;
      await ctx.cancellationShield(() => ctx.activity(step, work(plan, 'refund', 1)));
      result = 'changed';
    }
    await ctx.activity(step, work(plan, 'ship', 2));
    return result;
  },
  { updates: [changeOrder] },
);

// Takes items until the customer closes the cart. After every third item it continues as new.
const cart = defineWorkflow(
  'shop.cart',
  async (ctx, plan: Plan): Promise<string> => {
    const items: number[] = [];
    let closed = false;
    ctx.setSignalHandler(item, (added) => {
      items.push(added.number);
    });
    ctx.setSignalHandler(close, () => {
      closed = true;
    });
    ctx.setUpdateHandler(add, (added) => items.push(added.number));
    try {
      const packed = [...plan.packed];
      if (!plan.open) await ctx.activity(step, work(plan, 'open', 0));
      for (let done = 0; ; ) {
        await ctx.condition(`item-${done}`, () => closed || items.length > done);
        const number = items[done];
        if (number === undefined) return packed.join(',');
        await ctx.activity(step, work(plan, `pack-${number}`, 1));
        packed.push(number);
        done += 1;
        if (done >= 3 && items.length === done && !closed) return await ctx.continueAsNew([{ ...plan, open: true, packed }]);
      }
    } catch (error) {
      if (error instanceof CancelledError) {
        await ctx.cancellationShield(() => ctx.activity(step, work(plan, 'refund', 2)));
      }
      throw error;
    }
  },
  { signals: [item, close], updates: [add] },
);

function note(what: Step, phase: string): void {
  const line = { t: Date.now() / 1000, worker: process.env['WORKER_NAME'], id: what.id, step: what.step, phase };
  appendFileSync(process.env['STEPS_FILE'] as string, `${JSON.stringify(line)}\n`);
}

async function run(what: Step, signal?: AbortSignal): Promise<string> {
  note(what, 'start');
  await sleep(what.seconds * 1000, undefined, { signal });
  note(what, 'end');
  return what.step;
}

const worker = new Worker({
  endpoint: process.env['DURABLE_WORKFLOW_SERVER_URL'] as string,
  token: process.env['DURABLE_WORKFLOW_AUTH_TOKEN'] as string,
  taskQueue: process.env['TASK_QUEUE'] as string,
  workflows: [order, approval, parcel, fulfil, trip, cancelled, change, quoted, tidied, cart],
  activities: [
    implementActivity(step, async (_context, what) => run(what)),
    implementActivity(check, async (_context, what) => run(what)),
    implementActivity(quote, async (context, what) => run(what, context.signal)), // stops when the run is cancelled
    implementActivity(charge, async (_context, what) => {
      await run(what);
      throw ApplicationFailure.nonRetryable('The card is refused.', 'shop.card_refused');
    }),
  ],
});

const stop = new AbortController();
process.once('SIGTERM', () => stop.abort());
await worker.run({ signal: stop.signal });
