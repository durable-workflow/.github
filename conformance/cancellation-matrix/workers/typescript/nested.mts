// The workflow of ../../nested-v1.json: it awaits a scope's step in a scope inside it.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  cancels: boolean;
  idle: string;
}

export function nested({ CancelledError, defineActivity, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');

  return defineWorkflow('matrix.nested', async (ctx, input: Case): Promise<string[]> => {
    const said: string[] = [];
    try {
      await ctx.cancellationScope(async (outer) => {
        const open = outer.activity(withActivityOptions(step, { taskQueue: input.idle }), 'idle');
        open.ignore();
        await outer.sleep(2);
        if (input.cancels) outer.cancel('stop');
        await outer.cancellationScope(async () => {
          try {
            await open;
            said.push('ended');
          } catch (error) {
            if (error instanceof CancelledError) said.push('stopped');
            throw error;
          }
        });
      });
      said.push('left');
    } catch (error) {
      if (!(error instanceof CancelledError)) throw error;
      said.push('cancelled');
    }
    await ctx.activity(step, 'after');
    return said;
  });
}
