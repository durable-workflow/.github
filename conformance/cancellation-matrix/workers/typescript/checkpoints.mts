// The workflow of ../../checkpoints-v1.json: one task records twice from the same step.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  by: 'asked' | 'both' | 'corrected' | 'each' | 'ended' | 'group' | 'held' | 'killed' | 'own' | 'refused' | 'signal' | 'undeclared' | 'update';
  step: 'effect' | 'condition' | 'local' | 'locals' | 'none';
  then: 'alone' | 'group' | 'race' | 'scope' | 'shield';
  idle: string;
  wrong: keyof typeof wrong;
  early: boolean;
}

const wrong = { type: { MatrixCount: 'many' }, length: { MatrixNote: 'x'.repeat(2049) }, name: { 'Matrix.Count': 3 } };

export function checkpoints({ CancelledError, defineActivity, defineSignal, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const held = defineActivity<[label: string], string>('matrix.held');
  const note = defineUpdate<[text: string], string>('note');
  const cancel = defineUpdate<[which: string], string>('cancel');
  const go = defineSignal<[]>('go');
  const release = defineSignal<[]>('release');

  return defineWorkflow(
    'matrix.checkpoints',
    async (ctx, input: Case): Promise<string[]> => {
      const said: string[] = [];
      let arrived = false;
      ctx.setUpdateHandler(note, () => 'noted');
      ctx.setSignalHandler(go, () => {
        arrived = true;
      });
      if (input.by === 'held') {
        const [first, second] = [ctx.sleep(3), ctx.sleep(3)];
        second.ignore();
        await first;
        const scope = ctx.cancellationScope(async (at) => void at.sleep(1).ignore());
        const work = ctx.activity(step, 'work');
        work.ignore();
        await second;
        if (input.then === 'race') await ctx.race({ work, limit: ctx.sleep(60) });
        else if (input.then === 'group') await ctx.all([work, ctx.activity(step, 'beside')]);
        else await work;
        await scope;
        return ['held'];
      }
      if (input.by === 'own') await ctx.sleep(1);
      try {
        if (input.by === 'killed') await ctx.condition('go', () => arrived);
        else if (input.by !== 'refused' && input.by !== 'undeclared') await ctx.cancellationScope(async (scope) => {
          let inner: typeof scope | undefined;
          ctx.setUpdateHandler(cancel, () => {
            inner?.cancel('stop');
            scope.cancel('stop');
            return 'asked';
          });
          if (input.by === 'own') scope.cancel('stop');
          if (input.by === 'asked' || input.by === 'corrected') {
            await scope.sleep(3);
            scope.cancel('stop');
            return;
          }
          if (input.by === 'each') {
            await scope.cancellationScope(async (within) => {
              await within.sleep(3);
              within.cancel('stop');
            });
          }
          if (input.by === 'both') {
            await scope.cancellationScope(async (within) => {
              inner = within;
              await within.sleep(600);
            });
          }
          if (input.by === 'signal' || input.by === 'ended') {
            const open = scope.activity(withActivityOptions(step, { taskQueue: input.idle }), 'idle');
            open.ignore();
            await scope.cancellationScope(async (shield) => shield.condition('go', () => arrived), { shieldParent: true });
            said.push('met');
            await open;
            if (input.by === 'ended') return;
          }
          if (input.by === 'group') await scope.all([scope.condition('go', () => arrived), scope.sleep(600)]);
          await scope.sleep(600);
        });
      } catch (error) {
        if (!(error instanceof CancelledError)) throw error;
        if (!['asked', 'each', 'corrected'].includes(input.by)) said.push('cancelled');
      }
      const attributes = process.env['AFTER'] ? wrong[input.wrong] : { MatrixCount: 3 };
      if (input.by === 'refused' && input.early) ctx.upsertSearchAttributes(attributes);
      if (input.step === 'effect') await ctx.sideEffect(() => 'effect');
      else if (input.step === 'condition') await ctx.condition('already', () => true);
      else if (input.step === 'local') await ctx.localActivity(held, 'once');
      else if (input.step === 'locals') await ctx.all([ctx.localActivity(held, 'once'), ctx.localActivity(held, 'again')]);
      if (input.by === 'refused' && !input.early) ctx.upsertSearchAttributes(attributes);
      if (input.by === 'undeclared') await ctx.waitForSignal(release);
      said.push(input.step);
      if (input.by === 'corrected' && !process.env['AFTER']) {
        said.push(await ctx.activity(step, 'inner'));
        return said;
      }
      await ctx.cancellationScope(async (scope) => said.push(await scope.activity(step, 'inner')), { shieldParent: input.then === 'shield' });
      return said;
    },
    { signals: process.env['AFTER'] ? [go] : [go, release], updates: [cancel, note] },
  );
}
