// The workflow of ../../kept-v1.json: the run is cancelled while an activity runs, and the activity then ends normally.

type Sdk = typeof import('@durable-workflow/sdk');

export function kept({ ActivityFailure, CancelledError, defineActivity, defineSignal, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const held = defineActivity<[label: string], string>('matrix.held');

  return defineWorkflow('matrix.kept', async (ctx, { first, between, then }: { first: string; between: string; then: string }): Promise<void> => {
    const child = () => ctx.child('matrix.sleeper', { args: [{ seconds: 600 }] });
    const open: unknown[] = [];
    const already = () => ctx.condition('already', () => true);
    try {
      if (first === 'started') {
        const local = ctx.localActivity(held, 'kept');
        await already();
        await local;
      }
      if (first === 'left') {
        ctx.localActivity(held, 'kept').ignore();
        ctx.child('matrix.sleeper', { args: [{ seconds: 1 }], parentClosePolicy: 'abandon' }).ignore();
        return;
      }
      if (first.startsWith('shield_')) {
        const { step: later } = await ctx.cancellationShield(async () => {
          await ctx.sleep(3);
          const started = { step: (first === 'shield_timer' ? ctx.sleep(600) : first === 'shield_child' ? child() : Promise.all([child(), child()])) as Promise<unknown> };
          await ctx.localActivity(held, 'kept');
          return started;
        });
        await later;
      }
      if (first === 'side_late') await ctx.cancellationShield(async () => ctx.sleep(3));
      if (first.startsWith('side')) {
        const ended: string[] = [];
        await Promise.all([ctx.localActivity(held, 'kept').then(() => ended.push('local')), already().then(() => ended.push('condition'))]);
        if (first === 'side_signal') {
          await (ended[0] === 'local' ? ctx.activity(step, 'then') : ctx.sideEffect(() => 'then'));
          await ctx.sleep(1);
          await ctx.activity(step, 'after');
          return;
        }
      }
      if (first === 'timer') open.push(ctx.sleep(600));
      if (first === 'child') open.push(child());
      if (first === 'children') open.push(child(), child());
      if (first === 'group') open.push(ctx.all([child(), child()]));
      if (first === 'condition') open.push(ctx.condition('never', () => false));
      if (first === 'loser') await ctx.race({ child: child(), timer: ctx.sleep(1) });
      if (first === 'decided') await ctx.race({ child: child(), condition: already() });
      if (!/^(abandon|started|shield_|side)/.test(first)) await ctx.localActivity(held, 'kept');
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
      throw error;
    }
  }, { signals: [defineSignal<[]>('go')] });
}
