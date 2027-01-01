// The workflow of ../../conflicts-v1.json: something changes between a worker's reading of the history and its answer.

type Sdk = typeof import('@durable-workflow/sdk');

interface Case {
  how: 'answered' | 'decided' | 'late_behind' | 'late_limit' | 'late_race' | 'lost_wait' | 'ready';
  idle: string;
  race?: 'alone' | 'first' | 'second';
  true?: boolean;
}

export function conflicts({ CancelledError, defineActivity, defineSignal, defineUpdate, defineWorkflow, withActivityOptions }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const held = defineActivity<[label: string], string>('matrix.held');
  const note = defineUpdate<[text: string], string>('note');
  const cancel = defineUpdate<[which: string], string>('cancel');
  const go = defineSignal<[]>('go');
  const arrive = defineSignal<[]>('arrive');
  const other = defineSignal<[]>('other');

  return defineWorkflow(
    'matrix.conflicts',
    async (ctx, input: Case): Promise<string[]> => {
      const said: string[] = [];
      let open = false;
      ctx.setUpdateHandler(note, () => 'noted');
      ctx.setSignalHandler(go, () => {
        open = true;
      });
      if (input.how === 'late_race' || input.how === 'late_limit') {
        if (input.how === 'late_race') await ctx.race({ go: ctx.condition('go', () => open), child: ctx.child('matrix.sleeper', { args: [{ seconds: 4 }] }) });
        else await ctx.condition('go', () => open, { timeout: 4 });
        said.push(open ? 'met' : 'late');
        said.push(await ctx.localActivity(held, 'once'));
      } else if (input.how === 'late_behind') {
        let ready = false;
        const race = ctx.race({ condition: ctx.condition('ready', () => ready), child: ctx.child('matrix.sleeper', { args: [{ seconds: 4 }] }) });
        race.ignore();
        await ctx.waitForSignal(arrive);
        said.push(await ctx.localActivity(held, 'once'));
        ready = true;
        said.push((await race).key);
      } else if (input.how === 'ready') {
        const stopped = async (wait: Promise<unknown>): Promise<void> => {
          try {
            await wait;
          } catch (error) {
            if (!(error instanceof CancelledError)) throw error;
            said.push('cancelled');
          }
        };
        await ctx.cancellationScope(async (scope) => {
          const quick = scope.activity(step, 'quick');
          await scope.race({ quick, timer: scope.sleep(600) });
          scope.cancel('stop');
          await stopped(scope.sleep(600));
          await quick;
          said.push('activity');
          await scope.condition('condition', () => open);
          said.push('condition');
          await scope.waitForSignal(arrive);
          said.push('signal');
          await stopped(scope.condition('never', () => false));
        });
      } else {
        try {
          await ctx.cancellationScope(async (scope) => {
            ctx.setUpdateHandler(cancel, () => {
              scope.cancel('stop');
              return 'asked';
            });
            if (input.how === 'answered') {
              await scope.activity(withActivityOptions(step, { taskQueue: input.idle, startToCloseTimeout: 600, cancellationPolicy: 'wait_cancellation_completed' }), 'idle');
              return;
            }
            if (input.how === 'decided') {
              scope.cancel('stop');
              const wait = () => scope.condition('decided', () => input.true === true, input.true ? {} : { timeout: 0 });
              if (input.race === 'alone') await wait();
              else await scope.race(input.race === 'first' ? { wait: wait(), timer: scope.sleep(600) } : { timer: scope.sleep(600), wait: wait() });
              said.push('went on');
              return;
            }
            await scope.race({ a: scope.waitForSignal(arrive), b: scope.waitForSignal(arrive) });
            await scope.waitForSignal(other);
            scope.cancel('stop');
            said.push(await scope.cancellationScope(async (shield) => shield.activity(step, 'inner'), { shieldParent: true }));
            await scope.sleep(600);
          });
        } catch (error) {
          if (!(error instanceof CancelledError)) throw error;
          said.push('cancelled');
        }
      }
      said.push(await ctx.activity(step, 'after'));
      return said;
    },
    { signals: [arrive, go, other], updates: [cancel, note] },
  );
}
