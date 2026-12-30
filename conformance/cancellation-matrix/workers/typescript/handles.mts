// The workflow of ../../handles-v1.json: it waits for a handle, goes on, and is cancelled at the next step.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;

interface Case {
  place: 'run' | 'run_in_scope' | 'scope';
  handle: 'activity' | 'cancelled' | 'child' | 'open_shield' | 'shield' | 'started_activity' | 'started_child' | 'timer' | 'version' | 'winner';
  next: 'activity' | 'child' | 'condition' | 'group' | 'handle' | 'race' | 'timer';
  idle: string;
}

export function handles({ CancelledError, defineActivity, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const refund = defineActivity<[label: string, seconds: number], string>('matrix.refund');
  const cancel = defineUpdate<[target: string], string>('cancel');

  return defineWorkflow(
    'matrix.handle',
    async (ctx, input: Case): Promise<string> => {
      let where = 'start';
      const body = async (at: WorkflowContext): Promise<void> => {
        const child = () => at.child('matrix.sleeper', { args: [{ seconds: 3 }] });
        const idle = () => at.activity(withActivityOptions(step, { taskQueue: input.idle }), 'idle');
        // The result of a race's member that didn't win.
        const loser = async (member: () => PromiseLike<unknown>, seconds: number): Promise<void> => {
          const members = { member: member(), timer: at.sleep(seconds) } as Parameters<typeof at.race>[0];
          const { key } = await at.race(members);
          await (key === 'timer' ? members['member'] : members['timer']);
        };
        switch (input.handle) {
          case 'started_activity':
          case 'started_child': {
            const started = input.handle === 'started_child' ? child() : at.activity(refund, '1', 3);
            await at.sleep(1);
            await started;
            break;
          }
          case 'cancelled': {
            const race = at.race({ idle: idle(), timer: at.sleep(1) });
            await race;
            await race.cancelLosers();
            break;
          }
          case 'version':
            await at.getVersion('again', 1, 1);
            await at.sleep(1);
            await at.getVersion('again', 1, 1);
            break;
          case 'shield':
          case 'open_shield': {
            const refunded = at.activity(refund, '1', input.handle === 'shield' ? 3 : 6);
            await at.race({ refunded, timer: at.sleep(1) });
            await at.cancellationShield(async () => {
              await refunded;
            });
            break;
          }
          case 'activity':
            await loser(() => at.activity(refund, '1', 3), 1);
            break;
          case 'child':
            await loser(child, 1);
            break;
          case 'timer':
            await loser(() => at.activity(step, 'quick'), 3);
            break;
          case 'winner': {
            const quick = at.activity(step, 'quick');
            await at.race({ quick, timer: at.sleep(600) });
            await quick;
          }
        }
        where = 'next';
        if (input.next === 'timer') await at.sleep(600);
        else if (input.next === 'activity') await idle();
        else if (input.next === 'race') await at.race({ idle: idle(), timer: at.sleep(600) });
        else if (input.next === 'child') await at.child('matrix.sleeper', { args: [{ seconds: 600 }] });
        else if (input.next === 'group') await at.all([idle(), at.sleep(600)]);
        else if (input.next === 'condition') await at.condition('never', () => false);
        else await loser(idle, 1);
      };
      try {
        if (input.place === 'run') await body(ctx);
        else {
          await ctx.cancellationScope(async (scope) => {
            ctx.setUpdateHandler(cancel, () => {
              scope.cancel('stop');
              return 'asked';
            });
            await body(scope);
          });
        }
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        await ctx.activity(step, `cleanup ${where}`);
        await ctx.sleep(1);
        await ctx.activity(step, `cleanup ${where}`);
        if (input.place !== 'scope') throw error;
      }
      await ctx.activity(step, 'after');
      return 'went on';
    },
    { updates: [cancel] },
  );
}
