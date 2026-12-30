// The workflow of ../../layers-v1.json: a cancelled scope cleans up, and then the scope around it is cancelled.

type Sdk = typeof import('@durable-workflow/sdk');
type Scope = Parameters<Parameters<import('@durable-workflow/sdk').WorkflowContext['cancellationScope']>[0]>[0];

interface Case {
  by: 'client' | 'workflow';
  cleanup: 'deep' | 'group' | 'one' | 'two';
  waits: 'condition' | 'timer';
  guard: boolean;
  shape: '' | 'alone' | 'plain';
}

export function layers({ CancelledError, defineActivity, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const ordinary = defineActivity<[label: string], string>('matrix.held');
  const local = withActivityOptions(ordinary, { retryPolicy: { maxAttempts: 1 } });

  return defineWorkflow('matrix.layers', async (ctx, input: Case): Promise<string[]> => {
    const said: string[] = [];
    const held = async (label: string) => said.push(await ctx.localActivity(local, label));
    // TypeScript runs no local activity in a scope.
    const inside = async (scope: Scope, label: string) => said.push(await scope.activity(input.shape === '' ? step : ordinary, label));
    const stopped = async (body: () => Promise<unknown>, then: () => Promise<unknown> | void) => {
      try {
        await body();
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        await then();
        return error;
      }
      return undefined;
    };
    const shielded = (scope: Scope, body: (at: Scope) => Promise<unknown>) =>
      scope.cancellationScope(body, { shieldParent: true });
    const cleanup = async (scope: Scope) => {
      const name = input.shape === '' ? step : ordinary;
      if (input.cleanup === 'group') said.push(...(await scope.all([scope.activity(name, '1'), scope.activity(name, '2')])));
      else {
        await inside(scope, '1');
        if (input.cleanup === 'two') await inside(scope, '2');
      }
    };
    const guarded = async () => {
      if (input.cleanup === 'group') said.push(...(await Promise.all([ctx.localActivity(local, '1'), ctx.localActivity(local, '2')])));
      else {
        await held('1');
        if (input.cleanup === 'two') await held('2');
      }
    };
    const inner = async (scope: Scope) => {
      scope.cancel('stop');
      const error = await stopped(
        () => (input.waits === 'condition' ? scope.condition('never', () => false) : scope.sleep(600)),
        () => shielded(scope, cleanup),
      );
      if (error) throw error;
    };
    const middle = async (scope: Scope) => {
      await stopped(() => scope.cancellationScope(inner), () => void said.push('inner'));
      scope.cancel('stop');
      const error = await stopped(
        () => scope.sleep(600),
        () => shielded(scope, (at) => inside(at, 'middle')),
      );
      if (error) throw error;
    };
    await held('before');
    if (input.shape !== '') {
      const ended = await stopped(
        async () => {
          if (input.shape === 'alone') await stopped(() => ctx.cancellationScope(inner), () => void said.push('cancelled'));
          else if (input.guard) await ctx.cancellationShield(guarded);
          else await ctx.cancellationScope(cleanup, { shieldParent: true });
          await ctx.sleep(600);
        },
        () => ctx.cancellationShield(() => held('after')),
      );
      throw ended;
    }
    const error = await stopped(
      () =>
        ctx.cancellationScope(async (scope) => {
          await stopped(() => scope.cancellationScope(input.cleanup === 'deep' ? middle : inner), () => void said.push('cancelled'));
          if (input.by === 'workflow') scope.cancel('stop');
          const ended = await stopped(
            () => scope.sleep(600),
            () => shielded(scope, (at) => inside(at, 'outer')),
          );
          if (ended) throw ended;
        }),
      async () => {
        if (input.by === 'client') await ctx.cancellationShield(() => held('after'));
      },
    );
    if (error && input.by === 'client') throw error;
    await held('after');
    return said;
  });
}
