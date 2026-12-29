// The workflow of ../../starts-v1.json: a step is still open when the workflow cancels the scope that it was started in.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  open: 'activity' | 'child' | 'race' | 'timer';
  shield: boolean;
  next: 'activity' | 'remote' | 'local' | 'effect' | 'condition' | 'timer' | 'child' | 'scope' | 'none';
  awaits: boolean;
  policy: '' | 'abandon';
  idle: string;
}

export function starts({ CancelledError, defineActivity, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const refund = defineActivity<[label: string, seconds: number], string>('matrix.refund');

  return defineWorkflow('matrix.starts', async (ctx, input: Case): Promise<string[]> => {
    const steps = {
      activity: (at: typeof ctx) => at.activity(withActivityOptions(step, { taskQueue: input.idle }), 'idle'),
      child: (at: typeof ctx) => at.child('matrix.sleeper', { args: [{ seconds: 600 }], ...(input.policy ? { cancellationPolicy: input.policy } : {}) }),
      race: (at: typeof ctx) => at.race({ child: at.child('matrix.sleeper', { args: [{ seconds: 600 }] }), timer: at.sleep(600) }),
      timer: (at: typeof ctx) => at.sleep(600),
    };
    // In an object, so that leaving the scope doesn't wait for the step.
    const { scope, open } = await ctx.cancellationScope(async (at) => ({ scope: at, open: { step: steps[input.open](at) as Promise<unknown> } }));
    await ctx.sleep(1);
    scope.cancel('stop');
    if (input.shield) await ctx.cancellationShield(async () => ctx.sleep(input.next === 'none' ? 4 : 1));
    let next: Promise<unknown> = Promise.resolve();
    if (input.next === 'activity') next = ctx.activity(refund, 'next', 0);
    if (input.next === 'remote') await ctx.activity(withActivityOptions(step, { taskQueue: input.idle }), 'remote');
    if (input.next === 'local') await ctx.localActivity(refund, 'next', 0);
    if (input.next === 'effect') await ctx.sideEffect(() => 'effect');
    if (input.next === 'condition') await ctx.condition('already', () => true);
    if (input.next === 'timer') next = ctx.sleep(1);
    if (input.next === 'child') next = ctx.child('matrix.child');
    if (input.next === 'scope') await ctx.cancellationScope(async (at) => at.activity(refund, 'next', 0));
    let ended = 'left';
    if (input.awaits) {
      try {
        await open.step;
        ended = 'ended';
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        ended = 'stopped';
      }
    }
    await next;
    if (input.next !== 'none') await ctx.activity(step, 'after');
    if (process.env['REPLAY']) console.log(`result ${ended} ${input.next}`);
    return [ended, input.next];
  });
}
