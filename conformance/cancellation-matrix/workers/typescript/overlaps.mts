// The workflow of ../../overlaps-v1.json: a scope in a scope, and both are cancelled.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  by: 'client' | 'update' | 'workflow';
  silent: string;
  time: number;
}

export function overlaps({ CancelledError, defineActivity, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const refund = defineActivity<[label: string, seconds: number], string>('matrix.refund');
  const cancel = defineUpdate<[which: string], string>('cancel');

  return defineWorkflow(
    'matrix.overlap',
    async (ctx, input: Case): Promise<string> => {
      const refunds = (label: string) => ctx.cancellationShield(async () => ctx.activity(refund, label, 1));
      const silent = withActivityOptions(defineActivity<[], string>('matrix.silent'), {
        taskQueue: input.silent,
        startToCloseTimeout: 600,
        cancellationPolicy: 'wait_cancellation_completed',
        retryPolicy: { maxAttempts: 1 },
      });
      try {
        await ctx.cancellationScope(async (outer) => {
          try {
            await outer.cancellationScope(async (inner) => {
              ctx.setUpdateHandler(cancel, (which) => {
                (which === 'outer' ? outer : inner).cancel('stop');
                return 'asked';
              });
              if (input.by !== 'workflow') {
                await inner.activity(silent);
                return;
              }
              await inner.race({ silent: inner.activity(silent), timer: inner.sleep(2) });
              if (input.time === 0) inner.cancel('stop');
              else inner.cancel('stop', { cleanupTimeoutSeconds: input.time });
              outer.cancel('stop');
              await inner.sleep(600);
            });
          } catch (error) {
            if (!(error instanceof CancelledError)) throw error;
            await refunds('inner');
          }
          await outer.sleep(600);
        });
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        await refunds('outer');
        if (input.by === 'client') throw error;
      }
      return ctx.activity(step, 'after');
    },
    { updates: [cancel] },
  );
}
