// The workflow of ../../outside-v1.json: it awaits a step in a cancelled scope that the step wasn't started in.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;

interface Case {
  step: 'child' | 'loser';
  from: 'run' | 'around' | 'scope';
  by: 'workflow' | 'update';
  run: '' | 'cleanup' | 'held' | 'first';
  within: '' | 'shield' | 'scope';
  seconds: number;
}

export function outside({ CancelledError, defineActivity, defineUpdate, defineWorkflow }: Sdk) {
  const step = defineActivity<[label: string], string>('matrix.step');
  const cancel = defineUpdate<[which: string], string>('cancel');

  return defineWorkflow(
    'matrix.outside',
    async (run, input: Case): Promise<void> => {
      const said: string[] = [];
      // In an object, so that returning it doesn't wait for the step.
      const start = async (at: WorkflowContext) => {
        const open = at.child('matrix.sleeper', { args: [{ seconds: input.seconds }] });
        if (input.step === 'loser') await at.race({ step: open, first: at.sleep(1) });
        else open.ignore();
        return { open: open as PromiseLike<unknown> };
      };
      const see = async (open: PromiseLike<unknown>) => {
        try {
          await open;
          said.push('ended');
        } catch (error) {
          if (!(error instanceof CancelledError)) throw error;
          said.push('cancelled');
        }
      };
      const shielded = async (body: (at: WorkflowContext) => Promise<void>) =>
        input.within === 'scope' ? run.cancellationScope(body, { shieldParent: true }) : run.cancellationShield(async () => body(run));
      const cancelled = async (at: WorkflowContext, open?: PromiseLike<unknown>) =>
        at.cancellationScope(async (scope) => {
          run.setUpdateHandler(cancel, () => {
            scope.cancel('stop');
            return 'asked';
          });
          const own = open ?? (await start(scope)).open;
          if (input.by === 'workflow') scope.cancel('stop');
          await see(own);
          await scope.cancellationShield(async () => see(own));
          return { own };
        });
      const after = async (at: WorkflowContext, open: PromiseLike<unknown>) => {
        await see(open);
        await at.activity(step, said.join(','));
      };
      const body = async (at: WorkflowContext) => {
        const early = input.from === 'run' ? (await start(at)).open : undefined;
        if (input.run) await at.sleep(3);
        const { own } = input.from === 'around' ? await at.cancellationScope(async (outer) => cancelled(outer, (await start(outer)).open)) : await cancelled(at, early);
        await after(at, own);
      };
      if (!input.run) return body(run);
      if (input.run === 'first') {
        const { open } = await start(run);
        await shielded(async (at) => void (await at.sleep(3)));
        await cancelled(run, open);
        return shielded(async (at) => after(at, open));
      }
      if (input.run === 'held') {
        await shielded(body);
        await run.sleep(600);
        return;
      }
      try {
        await run.sleep(600);
      } catch (error) {
        if (error instanceof CancelledError) await shielded(body);
        throw error;
      }
    },
    { updates: [cancel] },
  );
}
