// The workflows of ../../losers-v1.json: one cancels the member that lost a race, and the other is the child in it.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;

type Member = { kind: 'child' | 'timer' | 'condition'; seconds: number } | { kind: 'group'; group: number[] } | { kind: 'signal' };

interface Case {
  members: Member[];
  cancels: number;
  pause: number;
  by: 'handle' | 'uncaught' | 'scope' | 'scope_awaited' | 'run' | 'failed_group';
  open: 'activity' | 'child';
  leaves: boolean;
  idle: string;
}

export function losers({ CancelledError, defineActivity, defineSignal, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const refuse = withActivityOptions(defineActivity<[label: string], string>('matrix.refuse'), { retryPolicy: { maxAttempts: 1 } });
  const never = defineSignal<[]>('never');

  const late = defineWorkflow('matrix.late', async (ctx, input: { seconds: number; fails: boolean }): Promise<string> => {
    if (input.seconds > 0) await ctx.sleep(input.seconds);
    if (input.fails) throw new Error('late');
    return 'late';
  });

  const workflow = defineWorkflow('matrix.losers', async (ctx, input: Case): Promise<string> => {
    const race = async (at: WorkflowContext) => {
      const child = (seconds: number) => at.child('matrix.late', { args: [{ seconds: Math.abs(seconds), fails: seconds < 0 }] });
      const member = (form: Member) => {
        if (form.kind === 'group') return at.all(form.group.map(child));
        if (form.kind === 'child') return child(form.seconds);
        if (form.kind === 'timer') return at.sleep(form.seconds);
        if (form.kind === 'signal') return at.waitForSignal(never);
        return at.condition('never', () => false, form.seconds ? { timeout: form.seconds } : {});
      };
      const members = Object.fromEntries(input.members.map((form, index) => [`m${index}`, member(form)])) as Parameters<typeof at.race>[0];
      const handle = at.race(members);
      let index: number;
      try {
        index = Number((await handle).key.slice(1));
      } catch {
        // The group won with its failure.
        index = input.members.findIndex((form) => form.kind === 'group');
      }
      return { handle, index, loser: { open: members[`m${input.cancels}`] } };
    };
    if (input.by === 'failed_group') {
      try {
        const left = await ctx.cancellationScope(async (at) => {
          const child = (seconds: number, fails: boolean) => at.child('matrix.late', { args: [{ seconds, fails }] });
          try {
            if (input.open === 'child') await at.all([child(1, true), child(60, false)]);
            else await at.all([at.activity(refuse, 'member'), at.activity(withActivityOptions(step, { taskQueue: input.idle }), 'idle')]);
          } catch (error) {
            console.log(`failed ${(error as Error).message}`);
          }
          if (!input.leaves) {
            at.cancel('stop');
            await at.sleep(1);
          }
          return at;
        });
        left.cancel('stop');
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
      }
      await ctx.sleep(4);
      await ctx.activity(step, 'after');
      return 'stopped';
    }
    let said = 'taken';
    let index: number;
    if (input.by.startsWith('scope')) {
      const ended = await ctx.cancellationScope(async (at) => ({ scope: at, ...(await race(at)) }));
      await ctx.sleep(4);
      ended.scope.cancel('stop');
      try {
        if (input.by === 'scope_awaited') await ended.loser.open;
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
      }
      index = ended.index;
    } else {
      const ended = await race(ctx);
      if (input.by === 'run') return JSON.stringify(await ended.loser.open);
      index = ended.index;
      await ctx.sleep(input.pause);
      if (process.env['CORRECTED']) {
        said = 'corrected';
      } else {
        try {
          await ended.handle.cancelLosers();
        } catch (error) {
          if (input.by === 'uncaught') throw error;
          console.log(`refused ${(error as Error).message}`);
          said = 'refused';
        }
      }
    }
    await ctx.sleep(1);
    await ctx.activity(step, 'after');
    return `${index} ${said}`;
  }, { signals: [never] });
  return [workflow, late];
}
