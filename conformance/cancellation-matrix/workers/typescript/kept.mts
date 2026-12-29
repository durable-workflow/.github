// The workflow of ../../kept-v1.json: the run is cancelled while an activity runs, and the activity then ends normally.

type Sdk = typeof import('@durable-workflow/sdk');

export function kept({ ActivityFailure, CancelledError, defineActivity, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const held = defineActivity<[label: string], string>('matrix.held');

  return defineWorkflow('matrix.kept', async (ctx, { first, between, then }: { first: string; between: string; then: string }): Promise<void> => {
    const child = () => ctx.child('matrix.sleeper', { args: [{ seconds: 600 }] });
    const open: unknown[] = [];
    try {
      if (first === 'timer') open.push(ctx.sleep(600));
      if (first === 'child') open.push(child());
      if (first === 'children') open.push(child(), child());
      if (first === 'group') open.push(ctx.all([child(), child()]));
      if (first === 'condition') open.push(ctx.condition('never', () => false));
      if (first === 'loser') await ctx.race({ child: child(), timer: ctx.sleep(1) });
      if (first === 'decided') await ctx.race({ child: child(), condition: ctx.condition('already', () => true) });
      if (first !== 'abandon') await ctx.localActivity(held, 'kept');
      if (between === 'again') await ctx.localActivity(held, 'again');
      if (between === 'fails') {
        try {
          await ctx.localActivity(held, 'fails');
        } catch (error) {
          if (!(error instanceof ActivityFailure)) throw error;
        }
      }
      if (between === 'value') await ctx.sideEffect(() => 'between');
      if (between === 'marker') await ctx.getVersion('between', 1, 1);
      if (then === 'nested') await ctx.cancellationScope(async (at) => at.cancellationScope(async (inner) => inner.activity(step, 'in the scope')));
      if (then === 'scope') await ctx.cancellationScope(async (at) => at.activity(step, 'in the scope'));
      if (then === 'child') await child();
      await ctx.sleep(600);
    } catch (error) {
      if (!(error instanceof CancelledError)) throw error;
      if (first === 'abandon') await ctx.activity(withActivityOptions(held, { cancellationPolicy: 'abandon', scheduleToCloseTimeout: 300 }), 'kept');
      else await ctx.activity(step, 'tidy');
      if (process.env['REPLAY']) console.log('result cancelled');
      throw error;
    }
  });
}
