// The workflow of ../../misread-v1.json: it reads a recorded value. TypeScript has no types for it at runtime.
// The first worker reads integers as `number`, which can't hold this one.

type Sdk = typeof import('@durable-workflow/sdk');

const exact = 9007199254740993n; // 2^53 + 1

/** How this worker reads integers. */
export const longs = process.env['READS'] === 'right' ? 'bigint' : 'number';

export function misread({ defineActivity, defineSignal, defineUpdate, defineWorkflow, implementActivity }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const number = defineActivity<[], bigint>('matrix.number');
  const text = defineActivity<[], string>('matrix.text');
  const take = defineUpdate<[value: bigint], string>('number');
  const go = defineSignal<[]>('go');
  const child = defineWorkflow('matrix.misread.child', async (): Promise<bigint> => exact);

  const workflow = defineWorkflow(
    'matrix.misread',
    async (ctx, { reads }: { reads: 'activity' | 'child' | 'stored' | 'update' }): Promise<string> => {
      let value: bigint | undefined;
      let open = false;
      ctx.setUpdateHandler(take, (given) => {
        value = given;
        return String(given);
      });
      ctx.setSignalHandler(go, () => {
        open = true;
      });
      try {
        if (reads === 'stored') return String((await ctx.activity(text)).length);
        if (reads === 'activity') value = await ctx.activity(number);
        else if (reads === 'child') value = await ctx.child(child);
        else await ctx.condition('go', () => open);
        return String(value);
      } catch {
        return ctx.activity(step, 'fallback');
      }
    },
    { signals: [go], updates: [take] },
  );
  return {
    workflows: [workflow, child],
    activities: [implementActivity(number, async () => exact), implementActivity(text, async () => 'x'.repeat(5000))],
  };
}
