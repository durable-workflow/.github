// The workflow of ../../steps.py: steps stand before a local activity or the opening of a scope in the same task.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  steps: string[];
  wakes: 'timer' | 'signal' | 'update';
  against: '' | 'child' | 'limit';
  next: 'local' | 'scope';
  idle: string;
  order?: 'external_signal' | 'service_call';
  loser?: 'signal' | 'condition';
  cancels?: 'own' | 'update' | 'client';
  failed?: 'activity';
}

export function stepsBefore({ ActivityFailure, CancelledError, ServiceOperationFailure, defineActivity, defineServiceOperation, defineSignal, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const held = defineActivity<[label: string], string>('matrix.held');
  const refuse = withActivityOptions(defineActivity<[label: string], string>('matrix.refuse'), { retryPolicy: { maxAttempts: 1 } });
  const cleanup = defineActivity<[label: string, trace: string[]], string>('matrix.cleanup');
  const go = defineSignal<[]>('go');
  const other = defineSignal<[]>('other');
  const arrive = defineSignal<[]>('arrive');
  const cancel = defineUpdate<[which: string], string>('cancel');
  const missing = defineServiceOperation<[], string>('nowhere', 'matrix', 'step');

  return defineWorkflow(
    'matrix.steps',
    async (ctx, input: Case): Promise<string[]> => {
      const said: string[] = [];
      const started: Promise<unknown>[] = [];
      if (input.order) {
        let signals = 0;
        ctx.setSignalHandler(go, () => void (signals += 1));
        const timer = ctx.sleep(5);
        if (input.order === 'external_signal') await ctx.signalExternalWorkflow('nobody', arrive);
        else await ctx.serviceOperation(missing).catch((error: unknown) => {
          if (!(error instanceof ServiceOperationFailure)) throw error;
        });
        const seen = String(signals);
        await timer;
        return [seen];
      }
      if (input.failed) {
        try {
          try {
            await ctx.all([ctx.activity(refuse, 'member'), ctx.activity(withActivityOptions(step, { taskQueue: input.idle, startToCloseTimeout: 600 }), 'open')]);
          } catch (error) {
            if (!(error instanceof ActivityFailure)) throw error;
          }
          return [await ctx.activity(step, 'after')];
        } catch (error) {
          if (error instanceof CancelledError) await ctx.activity(cleanup, 'tidy', []);
          throw error;
        }
      }
      if (input.loser) {
        const { scope, key, left } = await ctx.cancellationScope(async (at) => {
          const members = input.loser === 'signal' ? { go: at.waitForSignal(go), other: at.waitForSignal(other) } : { go: at.sleep(1), other: at.condition('other', () => false) };
          return { scope: at, key: (await at.race(members)).key, left: { over: members.other as Promise<unknown> } };
        });
        said.push(key);
        ctx.setUpdateHandler(cancel, () => {
          scope.cancel('stop');
          return 'asked';
        });
        if (input.cancels === 'own') scope.cancel('stop');
        try {
          await left.over;
          said.push('ended');
        } catch (error) {
          if (!(error instanceof CancelledError)) throw error;
          said.push('stopped');
        }
        await ctx.sleep(3);
        said.push(await ctx.activity(step, 'after'));
        return said;
      }
      const leftOpen = (at: typeof ctx) => at.race({ idle: at.activity(withActivityOptions(step, { taskQueue: input.idle, startToCloseTimeout: 600 }), 'idle'), timer: at.sleep(1) });
      const earlier = await ctx.cancellationScope(async (scope) => {
        await leftOpen(scope);
        return { scope };
      });
      const race = leftOpen(ctx);
      await race;
      let open = false;
      ctx.setSignalHandler(go, () => {
        open = true;
      });
      ctx.setUpdateHandler(cancel, (which) => {
        if (which === 'scope') earlier.scope.cancel('stop');
        open = true;
        return 'asked';
      });
      if (input.wakes === 'timer') {
        await ctx.sleep(1);
      } else {
        if (input.against === 'child') await ctx.race({ go: ctx.condition('go', () => open), child: ctx.child('matrix.sleeper', { args: [{ seconds: 3 }] }) });
        else await ctx.condition('go', () => open, { timeout: 3 });
        said.push(open ? 'met' : 'late');
      }
      for (const [nth, name] of input.steps.entries()) {
        if (name === 'activity') started.push(ctx.activity(step, 'step'));
        if (name === 'timer') started.push(ctx.sleep(1));
        if (name === 'child') started.push(ctx.child('matrix.child'));
        if (name === 'child_start') await ctx.child('matrix.child');
        if (name === 'external_signal') started.push(ctx.signalExternalWorkflow('nobody', arrive));
        if (name === 'service_call') ctx.startServiceOperation(missing).ignore();
        if (name === 'scope_cancel' && input.wakes !== 'update') earlier.scope.cancel('stop');
        if (name === 'loser_cancel') race.cancelLosers().ignore();
        if (name === 'memo') ctx.upsertMemo({ matrix: nth });
        if (name === 'search_attribute') ctx.upsertSearchAttributes({ MatrixStep: String(nth) }, { MatrixStep: 'keyword' });
        if (name === 'side_effect') await ctx.sideEffect(() => 'effect');
        if (name === 'version') await ctx.getVersion(`matrix-${nth}`, 1, 1);
        if (name === 'stream') ctx.appendWorkflowStream('matrix', [{ payload: nth }]);
        said.push(name);
      }
      said.push(input.next === 'local' ? await ctx.localActivity(held, 'once') : await ctx.cancellationScope(async (at) => at.activity(step, 'inner')));
      for (const taken of started) await taken;
      said.push(await ctx.activity(step, 'after'));
      return said;
    },
    { signals: [go, other], updates: [cancel] },
  );
}
