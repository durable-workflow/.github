// The workflow of ../../awaits-v1.json: a step of a scope is awaited outside of it.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  step: 'activity' | 'child' | 'timer';
  order: 'delivered' | 'prepare' | 'prepared' | 'run_first';
  idle: string;
}

export function awaits({ CancelledError, defineActivity, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const quick = defineActivity<[label: string], string>('matrix.step');
  const refunded = defineActivity<[label: string, seconds: number], string>('matrix.refund');
  const cancel = defineUpdate<[which: string], string>('cancel');

  return defineWorkflow(
    'matrix.await',
    async (ctx, input: Case): Promise<string> => {
      const refund = async (label: string) => ctx.cancellationShield(async () => ctx.activity(refunded, label, 1));
      // In an object, so that leaving the scope doesn't wait for the step.
      const open = await ctx.cancellationScope(async (at) => {
        ctx.setUpdateHandler(cancel, () => {
          at.cancel('stop');
          return 'asked';
        });
        if (input.step === 'child') return { step: at.child('matrix.sleeper', { args: [{ seconds: 600 }], cancellationPolicy: 'try_cancel' }) as Promise<unknown> };
        // The Server only takes a race of different kinds of steps.
        const step: Promise<unknown> = input.step === 'timer' ? at.sleep(600) : at.activity(withActivityOptions(quick, { taskQueue: input.idle }), 'idle');
        await at.race({ step, first: input.step === 'timer' ? at.activity(quick, 'first') : at.sleep(1) } as Parameters<typeof at.race>[0]);
        return { step };
      });
      if (input.order === 'run_first') await ctx.cancellationShield(async () => ctx.sleep(4));
      try {
        await open.step;
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        await refund('step');
      }
      if (input.order === 'run_first') return 'done';
      try {
        await ctx.sleep(600);
      } catch (error) {
        if (error instanceof CancelledError) await refund('run');
        throw error;
      }
      return 'never cancelled';
    },
    { updates: [cancel] },
  );
}
