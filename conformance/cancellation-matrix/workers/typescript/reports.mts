// The workflow of ../../reports-v1.json and ../../stored-v1.json: activities whose reports are large.

type Sdk = typeof import('@durable-workflow/sdk');

interface Step {
  local: boolean;
  step: 'activity' | 'side_effect' | 'stream' | 'timer' | 'child' | 'continue';
  within: '' | 'scope' | 'group' | 'policy';
  takes: number;
  bytes: number;
  beats: number;
  ticks: number;
  fails: boolean;
  calls: number;
  retry: { attempts: number; waits: number[]; final: string[] } | null;
  text?: string;
}
interface Case {
  plan: Step[];
  waits: number;
  returns: number;
  beside: number;
  text: string;
}

const EMPTY: Case = { plan: [], waits: 0, returns: 0, beside: 0, text: '' };
const xs = (count: number): string => 'x'.repeat(count);

export function reports({ ActivityFailure, ApplicationFailure, defineActivity, defineQuery, defineUpdate, defineWorkflow, implementActivity, withActivityOptions }: Sdk) {
  const first = defineActivity<[label: string], string>('matrix.step');
  const heavy = defineActivity<[number: number, step: Step], string>('matrix.heavy');
  const answer = defineUpdate<[wanted: Step], string>('answer');
  const told = defineQuery<[wanted: Step], string>('told');

  const workflow = defineWorkflow(
    'matrix.reports',
    async (ctx, { plan, waits, returns, beside }: Case): Promise<string> => {
      ctx.setUpdateHandler(answer, ({ bytes }) => xs(bytes));
      ctx.setQueryHandler(told, ({ bytes }) => xs(bytes));
      if (waits > 0) await ctx.sleep(waits);
      if (beside > 0) await ctx.race({ first: ctx.activity(first, 'first'), timer: ctx.sleep(beside) });
      for (const [number, given] of plan.entries()) {
        const { local, step, within, takes, bytes, retry } = given;
        const input: Step = { ...given, text: xs(takes) };
        const large = xs(bytes);
        const called = withActivityOptions(heavy, {
          ...(within === 'policy' ? { cancellationPolicy: 'wait_cancellation_completed' } : {}),
          ...(retry === null ? {} : { retryPolicy: { maxAttempts: retry.attempts, backoffSeconds: retry.waits, nonRetryableErrorTypes: retry.final } }),
        });
        try {
          if (step === 'side_effect') await ctx.sideEffect(() => large);
          else if (step === 'stream') ctx.appendWorkflowStream('output', [{ payload: large }]);
          else if (step === 'timer') await ctx.sleep(5);
          else if (step === 'child') await ctx.child(workflow, { args: [{ ...EMPTY, text: large }] });
          else if (step === 'continue') await ctx.continueAsNew([{ ...EMPTY, text: large }]);
          else if (within === 'scope') await ctx.cancellationScope((scope) => (local ? scope.localActivity(called, number, input) : scope.activity(called, number, input)));
          else if (within === 'group') await ctx.all(given.calls ? Array.from({ length: given.calls }, () => ctx.localActivity(called, number, input)) : [ctx.localActivity(called, number, input), ctx.sleep(1)]);
          else if (local) await ctx.localActivity(called, number, input);
          else await ctx.activity(called, number, input);
        } catch (error) {
          if (!(error instanceof ActivityFailure)) throw error;
          console.log('report caught', number, String(error).slice(0, 200));
        }
      }
      return `done${xs(returns)}`;
    },
    { updates: [answer], queries: [told] },
  );

  const activity = implementActivity(heavy, async (context, number, { beats, ticks, fails, bytes }) => {
    console.log(`report activity ${number}`);
    for (let at = 0; at < beats; at++) {
      await context.heartbeat({ details: { at: xs(100_000) } }).catch(() => undefined);
    }
    for (let at = 0; at < ticks; at++) {
      await context.heartbeat({ details: { at } });
    }
    if (fails) throw ApplicationFailure.nonRetryable('it broke', 'matrix.broken');
    return xs(bytes);
  });
  return { workflow, activity };
}
