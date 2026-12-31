// The workflow of ../../values.py: it sets one value, and then waits while the worker is replaced.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;

const ATTRIBUTES = {
  string: ['MatrixText', 'string'], keyword: ['MatrixKeyword', 'keyword'], keywords: ['MatrixTags', 'keyword_list'], float: ['MatrixRatio', 'float'],
} as const;

const nested = (kind: string, levels: number): unknown => Array.from({ length: levels }).reduce<unknown>((inner) => (kind === 'maps' ? { k: inner } : [inner]), null);

const depth = (value: unknown): number => {
  let levels = 0;
  for (let inner = value as any; inner !== null; inner = Array.isArray(inner) ? inner[0] : inner.k) levels += 1;
  return levels;
};

const raise = (message: unknown): never => { throw message === '' ? new RangeError() : new RangeError(String(message)); };

export function values({ ActivityFailure, ApplicationFailure, CancelledError, defineActivity, defineQuery, defineSignal, defineUpdate, defineWorkflow, implementActivity, withActivityOptions }: Sdk) {
  const trace = defineQuery<[value: unknown], string[]>('trace');
  const done = defineSignal<[value: unknown]>('done');
  const arrives = defineSignal<[value: unknown]>('value');
  const fits = {
    fits_map: defineSignal<[value: Record<string, unknown>]>('fits_map'),
    fits_list: defineSignal<[value: unknown[]]>('fits_list'),
    fits_optional: defineSignal<[value: string | null]>('fits_optional'),
    fits_float: defineSignal<[value: number]>('fits_float'),
  };
  const take = defineUpdate<[value: unknown], unknown>('value');
  const fails = defineUpdate<[value: unknown], unknown>('fail');
  const echo = defineActivity<[value: unknown], unknown>('matrix.echo');
  const fail = withActivityOptions(defineActivity<[message: unknown], unknown>('matrix.fail'), { retryPolicy: { maxAttempts: 1 } });

  const failTyped = defineActivity<[type: string], unknown>('matrix.fail.typed');

  const child = defineWorkflow('matrix.values.child', async (ctx: WorkflowContext, value: unknown, failing: boolean): Promise<unknown> => {
    await ctx.sideEffect(() => 1);
    return failing ? raise(value) : value;
  });

  /** Waits until the run is cancelled or its time is over, cleans up and ends as the case says. */
  const end = async (ctx: WorkflowContext, { where, how, by }: { where: string; how: string; by: string }): Promise<unknown> => {
    if (where === 'child') {
      return ctx.child('matrix.values', { args: [JSON.stringify({ place: 'ending', value: { where: 'scope', how, by } })], cancellationPolicy: 'wait_cancellation_completed' });
    }
    try {
      if (where === 'root') return await ctx.sleep(600);
      return await ctx.cancellationScope(async (scope) => {
        if (where === 'own_scope') scope.cancel('too slow');
        await scope.sleep(600);
      });
    } catch (error) {
      await ctx.cancellationShield(async () => {
        // In `own_scope`, the run is cancelled meanwhile.
        await ctx.sleep(how === 'too_late' ? 600 : where === 'own_scope' ? 6 : 1);
        if (how === 'gives_up') {
          await ctx.cancellationScope(async (scope) => {
            scope.cancel('the refund takes too long');
            await scope.sleep(600);
          });
        }
      });
      if (where === 'own_scope') {
        await ctx.sleep(600).catch((run: unknown) => {
          if (!(run instanceof CancelledError)) throw run; // here the run's cancellation arrives
        });
      }
      if (how === 'throws') throw new RangeError('the refund failed');
      if (how === 'wraps') throw new RangeError('the order was withdrawn', { cause: error });
      throw error;
    }
  };

  const workflow = defineWorkflow(
    'matrix.values',
    async (ctx: WorkflowContext, text: string): Promise<string> => {
      const given = JSON.parse(text) as { place: string; value: any; nested?: string; levels: number };
      const place = given.place;
      const value = given.nested ? nested(given.nested, given.levels) as any : given.value;
      const updated: unknown[] = [];
      ctx.setQueryHandler(trace, () => ['replayed']);
      ctx.setUpdateHandler(take, (given) => { updated.push(given); return given; });
      ctx.setUpdateHandler(fails, (given) => { updated.push(given); return raise(given); });
      const message = async (step: Promise<unknown>) => {
        try {
          await step;
        } catch (error) {
          return (error as Error).message;
        }
        return null;
      };
      const set = async (): Promise<unknown> => {
        switch (place) {
          case 'string':
          case 'keyword':
          case 'keywords':
          case 'float': {
            const [name, type] = ATTRIBUTES[place];
            ctx.upsertSearchAttributes({ [name]: value }, { [name]: type });
            return null;
          }
          case 'memo':
            ctx.upsertMemo({ value });
            return null;
          case 'activity':
            return ctx.activity(echo, value);
          case 'local':
            return ctx.localActivity(echo, value);
          case 'side_effect':
            return ctx.sideEffect(() => value);
          case 'child':
            return ctx.child(child, { args: [value, false] });
          case 'signal':
            return (await ctx.waitForSignal(arrives))[0];
          case 'fits_map':
          case 'fits_list':
          case 'fits_optional':
          case 'fits_float':
            return (await ctx.waitForSignal(fits[place]))[0];
          case 'message':
            return (await ctx.messageStream('values').receive(1))[0]!.args[0];
          case 'update':
          case 'update_error':
            await ctx.condition('value', () => updated.length > 0);
            return updated[0];
          case 'activity_error':
            return message(ctx.activity(fail, value));
          case 'local_error':
            return message(ctx.localActivity(fail, value));
          case 'clock': {
            ctx.setSignalHandler(arrives, (given) => { updated.push(given); });
            await ctx.activity(echo, 'first');
            const before = ctx.now();
            const met = await ctx.condition('go', () => updated.includes('go'), value ? { timeout: value } : undefined);
            const read = [before.toISOString(), ctx.now().toISOString(), met];
            return [await ctx.sideEffect(() => read), read];
          }
          case 'local_type':
            try {
              await ctx.localActivity(failTyped, value);
            } catch (error) {
              if (error instanceof ActivityFailure) return error.failureType;
              throw error;
            }
            return null;
          case 'open_wait': {
            if (value === 'condition') ctx.setSignalHandler(arrives, (given) => { updated.push(given); });
            const waits = value === 'signal' ? ctx.waitForSignal(arrives) : ctx.condition('value', () => updated.length > 0);
            const inside = await ctx.cancellationScope((scope) => scope.activity(echo, 'in the scope'));
            await waits;
            return inside;
          }
          case 'child_error':
            return message(ctx.child(child, { args: [value, true] }));
          case 'race': {
            ctx.setSignalHandler(arrives, (given) => { updated.push(given); });
            const children = (results: unknown[], options = {}) => ctx.all(results.map((result) => ctx.child(child, { args: [result, false], ...options })));
            const condition = () => ctx.condition('go', () => updated.includes('go'));
            const open = value.open === 'timer' ? ctx.sleep(600) : value.open === 'condition' ? condition() : children(['late', 'late'], { taskQueue: 'matrix-nowhere' });
            return (await ctx.race({ open, wins: value.wins === true ? condition() : children(value.wins) })).value;
          }
          case 'scope_reason':
            try {
              await ctx.cancellationScope(async (scope) => {
                const waits = scope.sleep(600);
                scope.cancel(value);
                await waits;
              });
            } catch (error) {
              if (error instanceof CancelledError && error.scopeId !== null) return error.reason;
              throw error;
            }
            return null;
          case 'ending':
            return end(ctx, value);
          case 'cancel_reason':
            try {
              await ctx.condition('never', () => false);
            } catch (error) {
              await ctx.cancellationShield(() => ctx.activity(echo, 'cleanup'));
              throw error;
            }
            return null;
          default:
            return null;
        }
      };
      const got = given.nested ? depth(await set()) : await set();
      const seen = place.startsWith('local_') ? { value: got, live: await ctx.sideEffect(() => got) } : { value: got };
      await ctx.sleep(1);
      await ctx.waitForSignal(done);
      return place === 'workflow_error' ? raise(value) : JSON.stringify(seen);
    },
    { signals: [done, arrives, ...Object.values(fits)], queries: [trace], updates: [take, fails] },
  );
  return {
    workflows: [workflow, child],
    activities: [implementActivity(echo, async (_context, value) => value), implementActivity(fail, async (_context, message) => raise(message)),
      implementActivity(failTyped, async (_context, type) => { throw ApplicationFailure.nonRetryable('it fails', type); })],
  };
}
