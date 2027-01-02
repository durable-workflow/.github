// The interpreter of the random programs: ../../random-programs.md has the format.

type Sdk = typeof import('@durable-workflow/sdk');
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;
type ScopeContext = import('@durable-workflow/sdk').ScopeContext;
type DurablePromise = import('@durable-workflow/sdk').DurablePromise<unknown>;
type ActivityOptions = import('@durable-workflow/sdk').ActivityOptions;
type ChildWorkflowOptions = import('@durable-workflow/sdk').ChildWorkflowOptions;

interface Step {
  op: string;
  id: number | string;
  keep: string;
  steps: Step[];
  clean?: Step[];
  members: Step[];
  step: Step;
  seconds?: number;
  session?: number;
  sid?: string;
  ttl?: number;
  closes?: boolean;
  signals: number;
  notes?: number;
  sets?: boolean;
  flag?: boolean;
  policy?: 'settle' | 'cancel_remaining';
  loser?: 'leave' | 'await' | 'cancel';
  winner?: boolean;
  ms: number;
  fails?: number;
  final?: boolean;
  attempts?: number;
  heartbeat?: number;
  every?: number;
  silent?: boolean;
  within?: number | boolean;
  limit?: number;
  backoff?: number;
  on_cancel?: ActivityOptions['cancellationPolicy'];
  on_close?: ChildWorkflowOptions['parentClosePolicy'];
  finally?: boolean;
  shield?: boolean;
  wrap?: boolean;
  /** The cleanup is in no shield. It has a shielded scope of its own. */
  bare?: boolean;
  local?: boolean;
  odd?: 'half' | 'nul';
}

const say = (what: string, about: object) => console.log(`program ${JSON.stringify({ what, ...about })}`);
/** What the text of an error or a heartbeat has, and JSON or PostgreSQL can't hold: half an emoji, as `slice()` can leave it, or a NUL. */
const odd = (step: Step) => (step.odd ? { half: ' \ud83d', nul: ' \0' }[step.odd] : '');
/** The steps that have taken their time, by run. */
const blocked = new Set<string>();
const defined = <T extends object>(options: T) => Object.fromEntries(Object.entries(options).filter(([, value]) => value !== undefined)) as { [K in keyof T]?: Exclude<T[K], undefined> };

export function programs({ ActivityFailure, ApplicationFailure, CancelledError, ChildWorkflowFailure, defineActivity, defineSignal, defineUpdate, defineWorkflow, implementActivity, withActivityOptions }: Sdk) {
  const work = defineActivity<[step: Step], string>('matrix.program.work');
  const go = defineSignal<unknown[]>('go');
  const cancel = defineUpdate<number[], string>('cancel');
  const note = defineUpdate<[], string>('note');

  /** A step failed, or the workflow cancelled it alone. The program goes on after that. */
  const failed = (error: unknown) =>
    error instanceof ActivityFailure || error instanceof ChildWorkflowFailure || (error instanceof CancelledError && error.scopeId === null && error.cancellationCause === null);
  /** The kind of a failure, and which step it was. Of a group, it's the member that failed first. */
  const why = ({ name, message }: Error) => [name, ...(/unlucky \d+|\d+ meant to fail/.exec(message) ?? [])].join(' ');
  const cancelled = (error: unknown) => error instanceof CancelledError && !failed(error);

  const workflow = defineWorkflow(
    'matrix.program',
    async (ctx: WorkflowContext, program: Step): Promise<[when: string, what: string][]> => {
      const seen: [when: string, what: string][] = [];
      const kept = new Map<string, DurablePromise>();
      const scopes = new Map<number | string, ScopeContext>();
      const left = new Map<number | string, ScopeContext>();
      let flag = false; // what a step with `sets` changes, and a condition with `flag` waits for
      let [signals, noted, cleaning, notes] = [0, 0, 0, Number(/\d+/.exec(String((program as { id?: string }).id))?.[0] ?? 0)];
      ctx.setSignalHandler(go, () => { signals += 1; });
      // program_check.py knows which ones make a wrong call. Only the update may fail.
      ctx.setUpdateHandler(note, async () => {
        noted += 1;
        const kind = notes++ % 3;
        if (kind === 2) await null;
        if (kind > 0) void ctx.sleep(Number.NaN);
        return 'noted';
      });
      ctx.setUpdateHandler(cancel, (...which) => {
        for (const number of which) {
          const scope = scopes.get(number);
          if (!scope) throw new Error('no such scope is open');
          scope.cancel('outside', { cleanupTimeoutSeconds: 600 });
        }
        return 'asked';
      });

      /** Notes what the workflow saw, and when. A replay has to come to the same. */
      const see = (step: Step, text: string) => {
        const [now, before] = [new Date(ctx.now()).toISOString(), seen.at(-1)?.[0] ?? ''];
        if (now < before) throw new Error(`FAULT the clock went back from ${before} to ${now}`);
        seen.push([now, `${step.op} ${step.id ?? step.keep ?? ''} ${text}`]);
      };
      const follow = async (at: WorkflowContext, steps: Step[]): Promise<void> => {
        for (const step of steps) {
          try {
            see(step, JSON.stringify(await take(at, step)) ?? 'done');
            flag ||= step.sets === true;
          } catch (error) {
            if (!failed(error)) throw error;
            see(step, why(error as Error));
          }
        }
      };
      /** Nothing may interrupt a cleanup. */
      const clean = async (at: WorkflowContext, steps: Step[]) => {
        cleaning += 1;
        try {
          await follow(at, steps);
        } catch (error) {
          throw cancelled(error) ? new Error('FAULT a cleanup was cancelled', { cause: String(error) }) : error;
        } finally {
          cleaning -= 1;
        }
      };

      /** A step that can also be a member of a group or a race. It starts here. */
      const start = (at: WorkflowContext, step: Step): DurablePromise => {
        switch (step.op) {
          case 'activity':
            return at[step.local ? 'localActivity' : 'activity'](withActivityOptions(work, defined({
              cancellationPolicy: step.on_cancel,
              heartbeatTimeout: step.heartbeat,
              scheduleToCloseTimeout: step.within as number | undefined,
              startToCloseTimeout: step.limit,
              workerSession: step.session ? { id: step.sid ?? ctx.runId, leaseSeconds: step.session, ...defined({ ttlSeconds: step.ttl }) } : undefined,
              retryPolicy: step.attempts ? { maxAttempts: step.attempts, backoffSeconds: (step.backoff ? [step.backoff] : [1, 2]).slice(0, step.attempts - 1) } : undefined,
            })), { seen: seen.slice(-1), ...step } as Step);
          case 'child':
            return at.child('matrix.program', { args: [step], ...defined({ cancellationPolicy: step.on_cancel, parentClosePolicy: step.on_close }) });
          case 'timer':
            return at.sleep(step.seconds!);
          case 'condition':
            if (step.flag) return at.condition(`flag-${step.id}`, () => flag, defined({ timeout: step.seconds }));
            return at.condition(`signals-${step.id}`, () => signals >= step.signals && noted >= (step.notes ?? 0), defined({ timeout: step.seconds }));
          case 'group': {
            const members = step.members.map((member) => {
              const started = start(at, member);
              if (member.sets) void started.then(() => (flag = true), () => undefined);
              return started;
            });
            return step.policy === 'settle' ? at.allSettled(members) : at.all(members, defined({ onFailure: step.policy as 'cancel_remaining' | undefined }));
          }
          default:
            throw new Error(`unknown step ${step.op}`);
        }
      };

      const race = async (at: WorkflowContext, step: Step) => {
        const members = step.members.map((member) => start(at, member)) as [DurablePromise, DurablePromise];
        let [won, failure]: [Awaited<ReturnType<typeof at.race>> | undefined, unknown] = [undefined, undefined];
        try {
          won = await at.race({ first: members[0], second: members[1] });
        } catch (error) {
          if (!failed(error)) throw error;
          failure = error;
        }
        // Of each pair, only one can fail.
        const winner = won ? Number(won.key === 'second') : step.members.findIndex(({ op }) => op !== 'timer' && op !== 'condition');
        see(step, `won by ${winner}`);
        if (step.winner) {
          try {
            see(step, `the winner again ${JSON.stringify(await members[winner])}`);
          } catch (error) {
            if (!failed(error)) throw error;
          }
        }
        const loser = members[1 - winner]!;
        if (step.keep) kept.set(step.keep, loser);
        else if (step.loser === 'await') {
          try {
            see(step, `lost ${JSON.stringify(await loser)}`);
          } catch (error) {
            if (!failed(error)) throw error;
            see(step, `lost ${why(error as Error)}`);
          }
        } else if (step.loser === 'cancel' && step.members[1 - winner]!.op === 'timer') await won?.cancelLosers();
        if (!won) throw failure;
        return won.value;
      };

      const join = async (step: Step) => {
        const open = kept.get(step.keep);
        if (!step.again) kept.delete(step.keep);
        try {
          return open ? await open : 'nothing';
        } catch (error) {
          if (!(error instanceof CancelledError) || failed(error)) throw error;
          // The step was cancelled with its own scope, which the workflow has left.
          const inIt = [...scopes.values()].some(({ scopeId }) => scopeId === error.scopeId);
          if (!cleaning && (inIt || ctx.signal.aborted)) throw error;
          return 'cancelled';
        }
      };

      const cleanScope = (at: WorkflowContext, step: Step) => (step.bare ? clean(at, step.clean!) : ctx.cancellationShield(() => clean(at, step.clean!)));

      const enter = async (at: WorkflowContext, step: Step) => {
        const before = ctx.signal.aborted;
        const body = async (scope: ScopeContext) => {
          scopes.set(step.id, scope);
          left.set(step.id, scope);
          say('opened', { run: ctx.runId, scope: step.id });
          try {
            await follow(scope, step.steps);
          } catch (error) {
            if (!cancelled(error)) throw error;
            see(step, 'interrupted');
            if (step.within) await cleanScope(scope, step);
            throw step.wrap ? new Error('wrapped', { cause: error }) : error;
          } finally {
            scopes.delete(step.id);
          }
        };
        try {
          await at.cancellationScope(body, { shieldParent: step.shield ?? false });
          return 'left';
        } catch (error) {
          const cause = error instanceof Error && error.message === 'wrapped' ? error.cause : error;
          if (!cancelled(cause)) throw error;
          if (step.clean && !step.within) await cleanScope(at, step);
          // It can have come from further out. Then it goes on.
          if (ctx.signal.aborted && !before) throw ctx.signal.reason;
          return 'cancelled';
        }
      };

      const take = async (at: WorkflowContext, step: Step): Promise<unknown> => {
        switch (step.op) {
          case 'block': {
            // The workflow's code takes long, but only once. A replay is quick, so what ended meanwhile comes before the next step in the history.
            const here = `${ctx.runId} ${step.id}`;
            if (!blocked.has(here)) {
              blocked.add(here);
              say('block', { run: ctx.runId, id: step.id, ms: step.ms });
              Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, step.ms);
            }
            return 'blocked';
          }
          case 'effect':
            // Another value each time that it runs, so the workflow may see only the first one.
            return at.sideEffect(() => {
              say('effect', { run: ctx.runId, id: step.id });
              return crypto.randomUUID();
            });
          case 'race':
            return race(at, step);
          case 'start': {
            const open = start(at, step.step);
            open.ignore();
            kept.set(step.keep, open);
            return 'started';
          }
          case 'join':
            return join(step);
          case 'through':
            // The workflow kept the scope, and uses it after it has left it.
            try {
              return await take(left.get(step.id)!, step.step);
            } catch (error) {
              if (!cancelled(error)) throw error;
              return 'cancelled';
            }
          case 'scope':
            return enter(at, step);
          case 'shield':
            return ctx.cancellationShield(() => follow(at, step.steps));
          case 'caught':
            // The workflow takes the cancellation here, and goes on without a shield.
            try {
              await follow(at, step.steps);
            } catch (error) {
              if (!cancelled(error)) throw error;
              return 'caught';
            }
            throw new Error('FAULT a call in a cancelled scope went on');
          case 'cancel':
            return (scopes.get(step.id) ?? (at as ScopeContext)).cancel('inside', { cleanupTimeoutSeconds: 600 });
          case 'fail':
            throw new Error(`${step.id} meant to fail${odd(step)}`);
          default: {
            if (!step.finally) return start(at, step);
            let done: Step | undefined;
            try {
              const value = await start(at, step);
              done = step;
              return value;
            } catch (error) {
              done = step;
              throw error;
            } finally {
              // Fails if the worker drops the run while it waits here. No other run may notice.
              done!.op;
            }
          }
        }
      };

      see({ op: 'run' } as Step, 'started');
      try {
        await follow(ctx, program.steps);
      } catch (error) {
        if (!cancelled(error)) throw error;
        if (!ctx.signal.aborted) throw new Error('FAULT the cancellation of a scope left it', { cause: String(error) });
        see({ op: 'run' } as Step, 'interrupted');
        await clean(ctx, program.clean!);
        await clean(ctx, [{ op: 'activity', id: 'cleaned', ms: 0, seen } as unknown as Step]);
        throw error;
      }
      return seen;
    },
    { signals: [go], updates: [cancel, note] },
  );

  const activity = implementActivity(work, async (context, step) => {
    const { runId, attemptNumber, activityAttemptId } = context.info;
    const about = { run: runId, id: step.id, attempt: attemptNumber, call: activityAttemptId, local: step.local ?? false };
    say('start', about);
    let how = 'stopped';
    try {
      const ends = performance.now() + step.ms;
      for (let left = step.ms; left > 0; left = ends - performance.now()) {
        if (!step.silent) {
          await context.heartbeat({ message: `goes on${odd(step)}`, details: { left, odd: odd(step) } });
          context.signal.throwIfAborted();
        }
        await new Promise((resolve) => setTimeout(resolve, Math.min(left, step.every ?? 300)));
      }
      how = attemptNumber <= (step.fails ?? 0) ? 'failed' : 'returned';
      if (how === 'failed' && step.final) throw ApplicationFailure.nonRetryable(`unlucky ${step.id}`, 'matrix.final');
      if (how === 'failed') throw new Error(`unlucky ${step.id}${odd(step)}`);
      if (step.closes) context.closeWorkerSession('done');
      return `did ${step.id}`;
    } finally {
      say('end', { how, ...about });
    }
  });

  return { workflow, activity };
}
