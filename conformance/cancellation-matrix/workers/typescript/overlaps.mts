// The workflow of ../../overlaps-v1.json: a scope in a scope, and both are cancelled.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  by: 'client' | 'later' | 'signal' | 'update' | 'workflow';
  silent: string;
  child: unknown;
  timer: boolean;
  time: number;
}

export function overlaps({ CancelledError, defineActivity, defineSignal, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const refund = defineActivity<[label: string, seconds: number], string>('matrix.refund');
  const cancel = defineUpdate<[which: string], string>('cancel');

  const cancelScope = defineSignal<[which: string]>('cancel_scope');
  const note = defineSignal<[text: string]>('note');

  return defineWorkflow(
    'matrix.overlap',
    async (ctx, input: Case): Promise<string> => {
      const refunds = (label: string) => ctx.cancellationShield(async () => ctx.activity(refund, label, 1));
      const silent = withActivityOptions(defineActivity<[], string>('matrix.silent'), {
        taskQueue: input.silent,
        startToCloseTimeout: 600,
        cancellationPolicy: input.by === 'later' ? 'try_cancel' : 'wait_cancellation_completed',
        retryPolicy: { maxAttempts: 1 },
      });
      try {
        await ctx.cancellationScope(async (outer) => {
          if (input.by === 'later') {
            outer.cancel('stop');
            await refunds('inner');
          }
          try {
            await outer.cancellationScope(async (inner) => {
              ctx.setUpdateHandler(cancel, (which) => {
                (which === 'outer' ? outer : inner).cancel('stop');
                return 'asked';
              });
              ctx.setSignalHandler(cancelScope, (which) => (which === 'outer' ? outer : inner).cancel('stop'));
              if (input.timer) {
                await inner.sleep(8);
                await inner.sleep(600);
              }
              if (input.child) {
                const child = inner.child('matrix.refund', { args: [input.child], cancellationPolicy: 'wait_cancellation_completed' });
                await inner.race({ child, timer: inner.sleep(1) });
                await inner.cancellationShield(async () => inner.sleep(4));
                await inner.sleep(600);
              }
              if (input.by === 'later') {
                const stopped = inner.activity(silent);
                inner.cancel('stop');
                await stopped;
                return;
              }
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
            if (!(error instanceof CancelledError) || input.by === 'later') throw error;
            await refunds('inner');
            if (input.by === 'signal') throw error;
          }
          await outer.sleep(600);
        });
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        await refunds('outer');
        if (input.by === 'client' || input.by === 'signal') throw error;
      }
      return ctx.activity(step, 'after');
    },
    { signals: [cancelScope, note], updates: [cancel] },
  );
}
