// The workflow of ../../nested-v1.json: it awaits a step in a scope inside the one that it was started in.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;

interface Case {
  start: 'outer' | 'root';
  open: 'activity' | 'child';
  cancels: boolean;
  seconds: number;
  idle: string;
  then: '' | 'inner' | 'behind';
  shield: boolean;
}

export function nested({ CancelledError, defineActivity, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const cancel = defineUpdate<[which: string], string>('cancel');

  return defineWorkflow(
    'matrix.nested',
    async (ctx, input: Case): Promise<string[]> => {
      const said: string[] = [];
      const start = (at: WorkflowContext) => {
        const open = input.open === 'child' ? at.child('matrix.sleeper', { args: [{ seconds: input.seconds }] }) : at.activity(withActivityOptions(step, { taskQueue: input.then === 'behind' ? 'nobody' : input.idle }), 'idle');
        open.ignore();
        return { open: open as PromiseLike<unknown> };
      };
      const wait = async (open: PromiseLike<unknown>) => {
        try {
          await open;
          said.push('ended');
        } catch (error) {
          if (error instanceof CancelledError) said.push('stopped');
          throw error;
        }
      };
      const passed = (error: unknown) => {
        if (!(error instanceof CancelledError)) throw error;
      };
      const note = async (name: string, work: PromiseLike<unknown>) => {
        try {
          await work;
          said.push(`${name} done`);
        } catch (error) {
          passed(error);
          said.push(`${name} cancelled`);
        }
      };
      const asks = (scope: { cancel(reason: string): void }) =>
        ctx.setUpdateHandler(cancel, () => {
          scope.cancel('stop');
          return 'asked';
        });
      try {
        if (input.start === 'root') {
          const { open } = start(ctx);
          await ctx.sleep(2);
          await ctx.cancellationScope(async (only) => {
            asks(only);
            await wait(open);
          });
        } else {
          await ctx.cancellationScope(async (outer) => {
            asks(outer);
            const { open } = start(outer);
            await outer.sleep(2);
            if (input.cancels) outer.cancel('stop');
            if (!input.then) return outer.cancellationScope(async () => wait(open));
            const behind = input.then === 'behind';
            await outer.cancellationScope(
              async (inner) => {
                if (!behind) await wait(open).catch(passed);
                await note('inner', behind ? inner.activity(withActivityOptions(step, { taskQueue: input.idle }), 'inner') : inner.activity(step, 'inner'));
              },
              { shieldParent: input.shield },
            );
            if (behind) await note('behind', outer.activity(step, 'behind'));
          });
        }
        said.push('left');
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        said.push('cancelled');
      }
      await ctx.activity(step, 'after');
      return said;
    },
    { updates: [cancel] },
  );
}
