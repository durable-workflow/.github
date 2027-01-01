// The interpreter of the programs of ../../messages.py. ../../message-programs.md describes them.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;
type ScopeContext = import('@durable-workflow/sdk').ScopeContext;
type Context = WorkflowContext | ScopeContext;

interface Step {
  op: string;
  name: string;
  names: [string, string];
  seconds: number;
  count: number;
  max: number;
  ms: number;
  steps: Step[];
}

interface Program {
  id: string;
  steps: Step[];
  totals: Record<string, number>;
  /** What the runs before this one read and counted. */
  read?: Record<string, number[]>;
  opens?: number;
  updates?: number;
}

/** Holds up the worker. */
const block = (ms: number) => { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms); };

export function messages({ CancelledError, defineActivity, defineSignal, defineUpdate, defineWorkflow, implementActivity }: Sdk) {
  const signals: Record<string, ReturnType<typeof defineSignal<[value: number]>>> = { a: defineSignal<[value: number]>('a'), b: defineSignal<[value: number]>('b') };
  const open = defineSignal<[value: number]>('open');
  const add = defineUpdate<[value: number], number>('add');
  const stop = defineUpdate<[ms: number], boolean>('stop');
  const step = defineActivity<[label: string], string>('matrix.step');
  const report = defineActivity<[read: string], string>('matrix.report');
  const busy = defineActivity<[ms: number], null>('matrix.busy');
  const beating = defineActivity<[ms: number], string>('matrix.beating');

  const workflow = defineWorkflow(
    'matrix.messages',
    async (ctx: WorkflowContext, text: string): Promise<string> => {
      const program = JSON.parse(text) as Program;
      const read: Record<string, number[]> = program.read ?? { a: [], b: [], s: [], t: [] };
      let { opens = 0, updates = 0 } = program;
      // A local activity can't run in a scope, nor in a task that has opened one.
      const hasScopes = /"op":"(scope|given_up|stoppable)/.test(text);
      ctx.setSignalHandler(open, () => { opens += 1; });
      ctx.setUpdateHandler(add, (value) => { updates += 1; return value; });
      let stoppable: { cancel(reason: string, options: { cleanupTimeoutSeconds: number }): void } | undefined;
      ctx.setUpdateHandler(stop, (ms) => {
        block(ms);
        stoppable?.cancel('given up', { cleanupTimeoutSeconds: 600 });
        return stoppable !== undefined;
      });

      const left = (name: string) => program.totals[name]! - read[name]!.length;
      const wait = async (at: Context, name: string) => { read[name]!.push((await at.waitForSignal(signals[name]!))[0]); };
      const take = async (at: Context, name: string, max: number) => {
        read[name]!.push(...(await at.messageStream(name).receive(max)).map((message) => Number(message.args[0])));
      };
      const opened = (at: Context, count: number, timeout?: number) => at.condition(`opens-${count}`, () => opens >= count, timeout ? { timeout } : undefined);
      const updated = (at: Context, count: number, timeout?: number) => at.condition(`updates-${count}`, () => updates >= count, timeout ? { timeout } : undefined);
      const givenUp = async (body: (at: Context) => Promise<void>, byUpdate = false) => {
        try {
          await ctx.cancellationScope(async (scope) => {
            if (byUpdate) stoppable = scope;
            else scope.cancel('given up', { cleanupTimeoutSeconds: 600 });
            await body(scope);
          });
        } catch (error) {
          if (!(error instanceof CancelledError) || ctx.signal.aborted) throw error;
        } finally {
          stoppable = undefined;
        }
      };
      const follow = async (at: Context, steps: Step[]): Promise<void> => {
        for (const one of steps) {
          let done: Step | undefined;
          try {
            await takeStep(at, one);
            done = one;
          } catch (error) {
            done = one;
            throw error;
          } finally {
            // Fails if the worker drops the run while it waits here. No other run may notice.
            done!.op;
          }
        }
      };
      const takeStep = async (at: Context, one: Step): Promise<void> => {
        switch (one.op) {
          case 'wait':
            if (left(one.name) > 0) await wait(at, one.name);
            break;
          case 'timed': {
            const args = await at.waitForSignal(signals[one.name]!, { timeout: one.seconds });
            if (args !== null) read[one.name]!.push(args[0]);
            break;
          }
          case 'race':
          case 'any':
            if (left('a') + left('b') > 0) {
              const members = { first: at.waitForSignal(signals[one.names[0]]!), second: at.waitForSignal(signals[one.names[1]]!) };
              const won = await (one.op === 'race' ? at.race(members) : at.any(members));
              read[one.names[won.key === 'first' ? 0 : 1]]!.push(won.value[0]);
            }
            break;
          case 'stream':
            if (left(one.name) > 0) await take(at, one.name, one.max);
            break;
          case 'given_up':
            if (left(one.name) > 0) await givenUp((scope) => wait(scope, one.name));
            break;
          case 'given_up_stream':
            if (left(one.name) > 0) await givenUp((scope) => take(scope, one.name, 1));
            break;
          case 'block':
            block(one.ms);
            break;
          case 'stoppable':
            if (left(one.name) > 0) await givenUp((scope) => (one.name in signals ? wait(scope, one.name) : take(scope, one.name, 1)), true);
            break;
          case 'sleep':
            await at.sleep(one.seconds);
            break;
          case 'activity':
            await at.activity(step, 'step');
            break;
          case 'beating':
            await at.activity(beating, one.ms);
            break;
          case 'local':
            await (hasScopes ? at.activity(step, 'step') : at.localActivity(busy, one.ms));
            break;
          case 'side_effect':
            await ctx.sideEffect(() => 1);
            break;
          case 'condition':
            await opened(at, one.count, one.seconds);
            break;
          case 'wait_update':
            await updated(at, one.count, one.seconds);
            break;
          case 'race_open':
            await at.race({ open: opened(at, one.count), late: at.sleep(one.seconds) });
            break;
          case 'race_update':
            await at.race({ updates: updated(at, one.count), late: at.sleep(one.seconds) });
            break;
          case 'race_timer':
            if ((await at.race({ never: at.condition('never', () => false), late: at.sleep(one.seconds) })).key === 'never') {
              throw new Error("a condition that's never true won the race");
            }
            break;
          case 'race_activity':
            await at.race({ step: at.activity(step, 'race'), late: at.sleep(600) });
            break;
          case 'group_open':
            await at.all([opened(at, one.count, one.seconds), at.sleep(1)]);
            break;
          case 'group_update':
            await at.all([updated(at, one.count, one.seconds), at.sleep(1)]);
            break;
          case 'group_activity':
          case 'group_timer':
            await at.all([at.activity(step, 'group'), at.sleep(one.seconds ?? 1)]);
            break;
          case 'scope':
            await at.cancellationScope((scope) => follow(scope, one.steps));
            break;
          case 'shield':
            await ctx.cancellationShield(() => follow(at, one.steps));
            break;
          case 'again': // The top level continues as new.
            break;
          default:
            throw new Error(`unknown step ${one.op}`);
        }
      };
      const rest = async (cancelled: boolean): Promise<string> => {
        for (const name of ['s', 't']) while (left(name) > 0) await take(ctx, name, 2);
        for (const name of ['b', 'a']) while (left(name) > 0) await wait(ctx, name);
        if (!cancelled) await updated(ctx, program.totals['updates']!);
        const result = JSON.stringify({ ...read, updates });
        await ctx.activity(report, result);
        return result;
      };
      try {
        for (const [index, one] of program.steps.entries()) {
          // Signals that a run took and nobody read end with it.
          if (one.op === 'again' && left('a') + left('b') === 0) {
            return await ctx.continueAsNew([JSON.stringify({ ...program, steps: program.steps.slice(index + 1), read, opens, updates })]);
          }
          await follow(ctx, [one]);
        }
        return await rest(false);
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        await ctx.cancellationShield(() => rest(true));
        throw error;
      }
    },
    { signals: [signals['a']!, signals['b']!, open], updates: [add, stop] },
  );
  return {
    workflow,
    activities: [
      implementActivity(report, async (_context, read) => read),
      implementActivity(beating, async (context, ms) => {
        await context.heartbeat();
        await new Promise<void>((resolve, reject) => {
          const done = setTimeout(resolve, ms);
          context.signal.addEventListener('abort', () => {
            clearTimeout(done);
            reject(context.signal.reason);
          });
        });
        return 'beating';
      }),
      implementActivity(busy, async (_context, ms) => {
        await new Promise((resolve) => setTimeout(resolve, ms));
        return null;
      }),
    ],
  };
}
