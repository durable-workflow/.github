// The workflow of ../../awaits-v1.json: a step of a scope is awaited outside of it.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  step: 'activity' | 'child' | 'timer';
  order: 'alone' | 'delivered' | 'prepare' | 'prepared' | 'run_first';
  idle: string;
  within: '' | 'beside' | 'cleanup' | 'outer' | 'outer_shield' | 'in_shield' | 'own_shield' | 'run_shield' | 'shield';
  seconds: number;
}

export function awaits({ CancelledError, defineActivity, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const quick = defineActivity<[label: string], string>('matrix.step');
  const refunded = defineActivity<[label: string, seconds: number], string>('matrix.refund');
  const cancel = defineUpdate<[which: string], string>('cancel');

  return defineWorkflow(
    'matrix.await',
    async (run, input: Case): Promise<string> => {
      const refund = async (label: string) => run.cancellationShield(async () => run.activity(refunded, label, 1));
      const shielded = input.within.endsWith('shield');
      // In an object, so that leaving the scope doesn't wait for the step.
      const begin = async (ctx: typeof run) => ctx.cancellationScope(async (at) => {
        run.setUpdateHandler(cancel, () => {
          at.cancel('stop');
          return 'asked';
        });
        if (input.within === 'cleanup') {
          at.cancel('stop');
          try {
            await at.sleep(600);
          } catch (error) {
            if (!(error instanceof CancelledError)) throw error;
          }
        }
        if (input.step === 'child') {
          const start = () => at.child('matrix.sleeper', { args: [{ seconds: input.seconds }], cancellationPolicy: 'try_cancel' }) as Promise<unknown>;
          const child = input.within === 'own_shield' || input.within === 'cleanup' ? (await at.cancellationShield(async () => ({ step: start() }))).step : start();
          if (shielded && input.within !== 'run_shield') {
            await at.cancellationShield(async () => at.sleep(4));
            at.cancel('stop');
          }
          if (input.within === 'in_shield') await at.cancellationShield(async () => child);
          return { step: child };
        }
        // The Server only takes a race of different kinds of steps.
        const race = async () => {
          const step: Promise<unknown> = input.step === 'timer' ? at.sleep(input.seconds) : at.activity(withActivityOptions(quick, { taskQueue: input.idle }), 'idle');
          await at.race({ step, first: input.step === 'timer' ? at.activity(quick, 'first') : at.sleep(1) } as Parameters<typeof at.race>[0]);
          return { step };
        };
        return input.within === 'cleanup' ? at.cancellationShield(race) : race();
      });
      const finish = async (ctx: typeof run, step: Promise<unknown>) => {
        try {
          await (shielded
            ? ctx.cancellationShield(async () => {
                if (input.within === 'run_shield') await ctx.sleep(4);
                await step;
              })
            : step);
        } catch (error) {
          if (!(error instanceof CancelledError)) throw error;
          await refund('step');
        }
        if (input.order === 'alone' || (input.order === 'run_first' && !input.within)) return 'done';
        try {
          await ctx.sleep(600);
        } catch (error) {
          if (error instanceof CancelledError) await refund('run');
          throw error;
        }
        return 'never cancelled';
      };
      const body = async (ctx: typeof run) => {
        const open = await begin(ctx);
        if (input.order === 'run_first' && !shielded) await ctx.cancellationShield(async () => ctx.sleep(4));
        return input.within === 'beside' ? ctx.cancellationScope(async (at) => finish(at, open.step)) : finish(ctx, open.step);
      };
      return input.within.startsWith('outer') ? run.cancellationScope(body) : body(run);
    },
    { updates: [cancel] },
  );
}
