// The workflows of ../../children-v1.json: one waits for a child and is cancelled, the other is the child.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;

interface Case {
  place: 'run' | 'scope' | 'run_in_scope' | 'shielded' | 'ended' | 'ended_itself';
  step: 'child' | 'group' | 'mixed' | 'settled' | 'any' | 'race' | 'fails' | 'held' | 'started' | 'started_before' | 'started_activity' | 'started_activities';
  policy: '' | 'try_cancel' | 'wait_cancellation_completed' | 'abandon';
  seconds: number;
  members: ('activity' | 'child' | 'timer' | 'refused' | 'held')[];
  idle: string;
  alone: boolean;
}

export function children({ CancelledError, ChildWorkflowFailure, defineActivity, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const refuse = withActivityOptions(defineActivity<[label: string], string>('matrix.refuse'), { retryPolicy: { maxAttempts: 1 } });
  const refund = defineActivity<[label: string, seconds: number], string>('matrix.refund');
  const cancel = defineUpdate<[target: string], string>('cancel');

  const sleeper = defineWorkflow('matrix.sleeper', async (ctx, { seconds }: { seconds: number }): Promise<string> => {
    try {
      await ctx.sleep(seconds);
    } catch (error) {
      if (error instanceof CancelledError) await ctx.cancellationShield(async () => ctx.activity(step, 'tidy'));
      throw error;
    }
    return 'slept';
  });

  const parent = defineWorkflow(
    'matrix.children',
    async (ctx, input: Case): Promise<string> => {
      const child = (at: WorkflowContext) =>
        at.child(sleeper, { args: [{ seconds: input.seconds }], ...(input.policy === '' ? {} : { cancellationPolicy: input.policy }), ...(input.alone ? { taskQueue: input.idle } : {}) });
      const held = (at: WorkflowContext) =>
        at.activity(withActivityOptions(step, { taskQueue: input.idle, heartbeatTimeout: 5, cancellationPolicy: 'wait_cancellation_completed' }), 'idle');
      const body = async (at: WorkflowContext): Promise<unknown> => {
        switch (input.step) {
          case 'child':
            return child(at);
          case 'held':
            return held(at);
          case 'group':
            return at.all([child(at), child(at)]);
          case 'mixed':
            return at.all(
              input.members.map((member) =>
                member === 'child' ? child(at) : member === 'held' ? held(at) : member === 'timer' ? at.sleep(600) : at.activity(withActivityOptions(step, { taskQueue: input.idle }), 'idle'),
              ),
            );
          case 'settled':
            return at.allSettled([at.activity(refuse, 'member'), at.activity(withActivityOptions(step, { taskQueue: input.idle }), 'idle')]);
          case 'any':
            return at.any({ refused: at.activity(refuse, 'member'), timer: at.sleep(600) });
          case 'race':
            return at.race({ child: child(at), timer: at.sleep(600) });
          case 'fails':
            return at.all([child(at), at.child('matrix.refusing')], { onFailure: 'cancel_remaining' }).catch((error: unknown) => {
              if (!(error instanceof ChildWorkflowFailure)) throw error;
            });
          case 'started':
            void child(at);
            return at.sleep(600);
          case 'started_before':
            return at.sleep(600);
        }
      };
      try {
        if (input.step === 'started_before') void child(ctx);
        if (input.place === 'run') await body(ctx);
        else if (input.place.startsWith('ended')) {
          await ctx.cancellationScope(async (scope) => {
            ctx.setUpdateHandler(cancel, () => {
              scope.cancel('stop');
              return 'asked';
            });
            if (input.step === 'started') void child(scope);
            if (input.step === 'started_activity') void scope.activity(refund, '1', 5);
            if (input.step === 'started_activities') void scope.all([scope.activity(refund, '1', 5), scope.activity(refund, '2', 5)]);
            await ctx.sleep(1);
            if (input.place === 'ended_itself') scope.cancel('stop');
          });
          await ctx.sleep(10); // outside the scope
        }
        else {
          await ctx.cancellationScope(
            async (scope) => {
              ctx.setUpdateHandler(cancel, () => {
                scope.cancel('stop');
                return 'asked';
              });
              return body(scope);
            },
            { shieldParent: input.place === 'shielded' },
          );
        }
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        if (input.step === 'mixed' || input.step === 'settled' || input.step === 'any' || input.alone) {
          await ctx.activity(step, 'cleanup');
          await ctx.sleep(1);
          await ctx.activity(step, 'cleanup');
        } else await ctx.cancellationShield(async () => ctx.activity(step, 'cleanup'));
        if (input.place !== 'scope') throw error;
      }
      await ctx.activity(step, 'after');
      return 'went on';
    },
    { updates: [cancel] },
  );
  return [parent, sleeper];
}
