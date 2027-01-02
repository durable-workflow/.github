// The TypeScript worker of the cancellation matrix. It registers one workflow
// that follows a case, a child workflow and three activities. See README.md.
//
// DW_SERVER_URL, DW_AUTH_TOKEN, TASK_QUEUE and CACHE_SIZE come from the
// environment. It prints "ready" once it runs, and stops on SIGTERM.

import { existsSync, readFileSync } from 'node:fs';

import { children } from './children.mts';
import { handles } from './handles.mts';
import { overlaps } from './overlaps.mts';
import { programs as randomPrograms } from './programs.mts';
import { awaits } from './awaits.mts';
import { kept } from './kept.mts';
import { layers } from './layers.mts';
import { losers } from './losers.mts';
import { checkpoints } from './checkpoints.mts';
import { conflicts } from './conflicts.mts';
import { longs, misread } from './misread.mts';
import { nested } from './nested.mts';
import { outside } from './outside.mts';
import { starts } from './starts.mts';
import { stepsBefore } from './steps.mts';
import { messages } from './messages.mts';
import { unwritable } from './unwritable.mts';
import { reports } from './reports.mts';
import { values } from './values.mts';

const sdk = (await import(process.env['SDK_MODULE'] ?? '@durable-workflow/sdk')) as typeof import('@durable-workflow/sdk');
const {
  ActivityFailure,
  ApplicationFailure,
  CancelledError,
  ChildWorkflowFailure,
  defineActivity,
  defineQuery,
  defineServiceOperation,
  defineSignal,
  defineUpdate,
  defineWorkflow,
  fromEnvelope,
  implementActivity,
  replay,
  ServiceOperationFailure,
  withActivityOptions,
  Worker,
} = sdk;
type WorkflowContext = import('@durable-workflow/sdk').WorkflowContext;
type ScopeContext = import('@durable-workflow/sdk').ScopeContext;

interface Case {
  target: 'run' | 'scope' | 'inner' | 'outer';
  by: 'client' | 'signal' | 'update' | 'workflow';
  before: 'nothing' | 'side_effect' | 'version' | 'memo' | 'search_attribute';
  step: string;
  look: 'group' | 'member';
  /** Whether the step settles soon by itself, where a clock decides that. */
  settles: boolean;
  /** Whether an activity comes before everything else. */
  lead: boolean;
  /** Whether the workflow has no step after the one the case is about. */
  last: boolean;
  cleanup: string[];
}

const step = defineActivity<[label: string], string>('matrix.step');
const refuse = withActivityOptions(defineActivity<[label: string], string>('matrix.refuse'), { retryPolicy: { maxAttempts: 1 } });
// It sends no heartbeat, so it never learns that it was cancelled.
const stopping = withActivityOptions(step, { cancellationPolicy: 'wait_cancellation_completed', retryPolicy: { maxAttempts: 1 } });
// A worker that is replaced during the cleanup leaves its attempt to the next one.
const cleanupStep = withActivityOptions(defineActivity<[label: string, trace: string[]], string>('matrix.cleanup'), { retryPolicy: { maxAttempts: 5 } });
const afterwards = defineActivity<[label: string], string>(process.env['AFTER'] || 'matrix.step');
const work = defineActivity<[label: string], string>('matrix.work');
const refund = defineActivity<[label: string, seconds: number], string>('matrix.refund');
const silent = withActivityOptions(defineActivity<[], string>('matrix.silent'), {
  startToCloseTimeout: 600,
  cancellationPolicy: 'wait_cancellation_completed',
  retryPolicy: { maxAttempts: 1 },
});
const quick = defineActivity<[label: string], string>('matrix.local');
const nobody = withActivityOptions(step, { taskQueue: 'nobody' });
const held = defineActivity<[label: string], string>('matrix.held');
const odd = defineActivity<[label: string], string>('matrix.odd');
const failing = withActivityOptions(defineActivity<[label: string], string>('matrix.failing'), { retryPolicy: { maxAttempts: 1 } });
const undeclared = defineSignal<[]>('undeclared');
const go = defineSignal<[]>('go');
const stop = defineSignal<[]>('stop');
const arrive = defineSignal<[]>('arrive');
const cancelScope = defineUpdate<[], string>('cancel');
const trace = defineQuery<[], string[]>('trace');

const child = defineWorkflow('matrix.child', async () => 'child');
const refusing = defineWorkflow('matrix.refusing', async (): Promise<string> => {
  throw new Error('the card is closed');
});

const flow = defineWorkflow(
  'matrix.case',
  async (ctx, input: Case) => {
    const seen: string[] = [];
    let open = false;
    let scopeToCancel: ScopeContext | undefined;
    let asked = false;
    const cancel = (): void => {
      asked = true;
      scopeToCancel?.cancel('stop');
    };
    ctx.setQueryHandler(trace, () => [...seen]);
    ctx.setSignalHandler(go, () => {
      open = true;
    });
    ctx.setSignalHandler(stop, cancel);
    ctx.setUpdateHandler(cancelScope, () => {
      cancel();
      return 'asked';
    });
    const target = (scope: ScopeContext): void => {
      scopeToCancel = scope;
      if (asked) {
        scope.cancel('stop');
      }
    };
    const long = input.settles ? 8 : 600;

    const run = async (at: WorkflowContext, kind: string): Promise<string> => {
      switch (kind) {
        case 'activity':
          return at.activity(step, 'step');
        case 'stopping_activity':
          return at.activity(stopping, 'step');
        case 'local_activity':
          return at.localActivity(step, 'local');
        case 'timer':
          await at.sleep(long);
          return 'fired';
        case 'child':
          return at.child(child);
        case 'condition':
          return String(await at.condition('go', () => open));
        case 'condition_timeout':
          return String(await at.condition('never', () => false, { timeout: long }));
        case 'condition_true':
          return String(await at.condition('already', () => true));
        case 'signal':
          await at.waitForSignal(arrive);
          return 'arrived';
        case 'group': {
          const work = at.activity(step, 'member');
          if (input.look === 'member') {
            void work.then(
              () => seen.push('member:done'),
              () => seen.push('member:cancelled'),
            );
          }
          await at.all([work, at.sleep(long)]);
          return 'all';
        }
        case 'group_failed':
          try {
            await at.all([at.activity(failing, 'member'), at.sleep(600)], { onFailure: 'cancel_remaining' });
            return 'all';
          } catch (error) {
            if (error instanceof CancelledError) {
              throw error;
            }
            return 'failed';
          }
        case 'selection': {
          const won = await at.race({ work: at.activity(step, 'member'), timeout: at.sleep(600) });
          return won.key;
        }
        case 'version':
          return String(await at.getVersion('matrix-step', 1, 1));
        case 'side_effect':
          return at.sideEffect(() => 'noted');
        case 'memo':
          at.upsertMemo({ matrix: 'step' });
          return 'memo';
        case 'search_attribute':
          at.upsertSearchAttributes({ MatrixStep: 'step' }, { MatrixStep: 'keyword' });
          return 'attribute';
        case 'open_scope':
          return at.cancellationScope(async (scope) => scope.activity(step, 'step'));
        default:
          throw ApplicationFailure.nonRetryable(`no step ${kind}`, 'MatrixCase');
      }
    };
    const before = async (at: WorkflowContext): Promise<void> => {
      if (input.before === 'side_effect') {
        await at.sideEffect(() => 'before');
      } else if (input.before === 'version') {
        await at.getVersion('matrix-before', 1, 1);
      } else if (input.before === 'memo') {
        at.upsertMemo({ matrix: 'before' });
      } else if (input.before === 'search_attribute') {
        at.upsertSearchAttributes({ MatrixBefore: 'before' }, { MatrixBefore: 'keyword' });
      }
    };
    const work = async (at: WorkflowContext): Promise<void> => {
      await before(at);
      seen.push(`step:${await run(at, input.step)}`);
      if (input.last) {
        return;
      }
      // Where a cancellation that came too late for the step is seen.
      await at.activity(step, 'after');
      seen.push('after');
    };
    const inScope = input.target === 'run_in_scope' || input.target === 'run_in_inner';
    const cleanUp = async (): Promise<void> => {
      for (const [index, kind] of input.cleanup.entries()) {
        const label = `cleanup:${index + 1}`;
        if (kind === 'activity') {
          await ctx.activity(cleanupStep, label, [...seen]);
        } else if (kind === 'timer') {
          await ctx.sleep(1);
        } else {
          await ctx.race({ work: ctx.activity(cleanupStep, label, [...seen]), timeout: ctx.sleep(600) });
        }
        seen.push(label);
      }
    };
    /** Runs `body`, and the cleanup if it is cancelled. */
    const guard = async (body: () => Promise<unknown>, rethrow: boolean): Promise<void> => {
      try {
        await body();
      } catch (error) {
        if (!(error instanceof CancelledError)) {
          throw error;
        }
        seen.push('cancelled');
        await cleanUp();
        if (rethrow) {
          throw error;
        }
      }
    };

    const lead = async (at: WorkflowContext): Promise<void> => {
      if (input.lead) {
        await at.activity(step, 'lead');
      }
      seen.push('lead');
    };
    if (!inScope) {
      await lead(ctx);
    }
    const cancelled = (at: WorkflowContext, body: (scope: ScopeContext) => Promise<void>): Promise<void> =>
      guard(
        () =>
          at.cancellationScope(async (scope) => {
            target(scope);
            if (input.by === 'workflow') {
              scope.cancel('stop');
            }
            await body(scope);
          }),
        false,
      );
    if (input.target === 'run') {
      await guard(() => work(ctx), true);
    } else if (inScope) {
      const body = async (scope: ScopeContext): Promise<void> => {
        await lead(scope);
        await work(scope);
      };
      await guard(() => ctx.cancellationScope((outer) => (input.target === 'run_in_inner' ? outer.cancellationScope(body) : body(outer))), true);
    } else if (input.target === 'scope') {
      await cancelled(ctx, work);
    } else if (input.target === 'inner') {
      await ctx.cancellationScope((outer) => cancelled(outer, work));
    } else {
      await cancelled(ctx, (outer) => outer.cancellationScope(work) as unknown as Promise<void>);
    }
    if (!input.last) {
      await ctx.activity(cleanupStep, 'end', [...seen]);
    }
    return seen;
  },
  { signals: [go, stop, arrive], queries: [trace], updates: [cancelScope] },
);

interface ExitCase {
  place: 'root' | 'scope' | 'inner' | 'scope_in_shield' | 'shield_in_scope';
  leaves: 'same' | 'wrapped' | 'replaced' | 'handled' | 'handled_outside';
  catches: 'type' | 'scope_id' | 'any';
  cleans: 'nothing' | 'plain' | 'again' | 'shield' | 'saga';
  ends: 'same' | 'wrapped' | 'replaced' | 'returns';
  /** Whether a side effect is recorded right before the error leaves the scope. */
  records: boolean;
  step: string;
  settles: boolean;
}

/** Follows a case of exits.py: a cancellation that leaves a scope. */
const exitFlow = defineWorkflow(
  'matrix.exit',
  async (ctx, input: ExitCase) => {
    const seen: string[] = [];
    let open = false;
    let outermost: ScopeContext | undefined;
    ctx.setQueryHandler(trace, () => [...seen]);
    ctx.setSignalHandler(go, () => {
      open = true;
    });
    ctx.setUpdateHandler(cancelScope, () => {
      outermost?.cancel('stop');
      return 'asked';
    });
    const long = input.settles ? 8 : 600;
    const wait = async (at: WorkflowContext): Promise<void> => {
      switch (input.step) {
        case 'activity':
          await at.activity(step, 'step');
          return;
        case 'timer':
          await at.sleep(long);
          return;
        case 'child':
          await at.child(child);
          return;
        case 'condition':
          await at.condition('go', () => open);
          return;
        case 'group':
          await at.all([at.activity(step, 'member'), at.sleep(long)]);
          return;
        case 'selection':
          await at.race({ work: at.activity(step, 'member'), timeout: at.sleep(600) });
          return;
        default:
          throw ApplicationFailure.nonRetryable(`no step ${input.step}`, 'MatrixCase');
      }
    };
    /** The innermost scope: what the case does with the cancellation before it leaves. */
    const inside = async (scope: ScopeContext): Promise<void> => {
      outermost ??= scope;
      // In a shield inside the scope, a step started with `scope` would still belong to the scope.
      const at = input.place === 'shield_in_scope' ? ctx : scope;
      const waiting = async (): Promise<void> => {
        await wait(at);
        if (input.place.includes('shield')) {
          await at.activity(step, 'held');
          console.log('held');
        }
      };
      try {
        if (input.place === 'shield_in_scope') {
          await ctx.cancellationShield(waiting);
          await scope.activity(step, 'after');
        } else {
          await waiting();
        }
      } catch (error) {
        if (input.records) {
          await ctx.sideEffect(() => 'leaving');
        }
        if (input.leaves === 'handled') {
          return;
        }
        if (input.leaves === 'wrapped') {
          throw new Error('wrapped', { cause: error });
        }
        throw input.leaves === 'replaced' ? new Error('replaced') : error;
      }
    };
    const scoped = (): Promise<void> => {
      if (input.place !== 'inner') {
        return ctx.cancellationScope(inside);
      }
      return ctx.cancellationScope(async (outer) => {
        outermost = outer;
        try {
          await outer.cancellationScope(inside);
        } catch (error) {
          if (input.leaves !== 'handled_outside') {
            throw error;
          }
        }
      });
    };
    const main = async (): Promise<void> => {
      await (input.place === 'root' ? wait(ctx) : input.place === 'scope_in_shield' ? ctx.cancellationShield(scoped) : scoped());
      // The scope returned, so the run's cancellation arrives here.
      await ctx.activity(step, 'after');
    };
    const caught = (error: unknown): string =>
      error instanceof CancelledError ? (error.scopeId === 'root' ? 'run' : 'scope') : error instanceof Error && error.cause instanceof CancelledError ? 'wrapped' : 'replaced';
    const catches = (error: unknown): boolean =>
      input.catches === 'any' || (error instanceof CancelledError && (input.catches === 'type' || error.scopeId === outermost?.scopeId));

    await ctx.activity(step, 'lead');
    if (input.cleans === 'saga') {
      return ctx.saga().run(async (saga) => {
        saga.addCompensation(cleanupStep, '1', []);
        saga.addCompensation(cleanupStep, '2', []);
        await main();
        return seen;
      });
    }
    try {
      await main();
    } catch (error) {
      if (!catches(error)) {
        throw error;
      }
      seen.push('caught');
      console.log(`caught:${caught(error)}`);
      const first = (): Promise<string> => ctx.activity(cleanupStep, '1', []);
      const both = async (): Promise<void> => {
        await first();
        await ctx.activity(cleanupStep, '2', []);
      };
      if (input.cleans === 'again') {
        await first().catch((interrupted: unknown) => {
          if (interrupted instanceof CancelledError) {
            return first();
          }
          throw interrupted;
        });
        await ctx.activity(cleanupStep, '2', []);
      } else if (input.cleans === 'shield') {
        await ctx.cancellationShield(both);
      } else if (input.cleans === 'plain') {
        await both();
      }
      seen.push('cleaned');
      if (input.ends === 'wrapped') {
        throw new Error('wrapped', { cause: error });
      }
      if (input.ends !== 'returns') {
        throw input.ends === 'replaced' ? new Error('replaced') : error;
      }
    }
    return seen;
  },
  { signals: [go], queries: [trace], updates: [cancelScope] },
);

const other = defineSignal<[]>('other');

/** The steps of cleanups-v1.json that no other suite uses in a cleanup. */
const steps = (ctx: WorkflowContext) => ({
  activity: () => ctx.activity(step, 'tidy'),
  refused: () => ctx.activity(refuse, 'tidy'),
  child_refused: () => ctx.child(refusing),
  local_activity: () => ctx.localActivity(quick, 'tidy'),
  local_group: () => ctx.all([ctx.localActivity(quick, 'tidy'), ctx.localActivity(quick, 'tidy')]),
  timer: () => ctx.sleep(1),
  side_effect: () => ctx.sideEffect(() => 'tidy'),
  version: () => ctx.getVersion('tidy', 1, 1),
  memo: async () => ctx.upsertMemo({ matrix: 'tidy' }),
  selection_timer: () => ctx.race({ work: ctx.activity(nobody, 'tidy'), timeout: ctx.sleep(1) }),
  children: () => ctx.all([ctx.child(child), ctx.child(child)]),
  signal_wait: () => ctx.waitForSignal(arrive),
  // Nobody has this ID. History shows that the Server got the signal.
  external_signal: () => ctx.signalExternalWorkflow('nobody', arrive),
  service_call: async () => {
    await ctx.serviceOperation(defineServiceOperation<[], string>('nowhere', 'matrix', 'tidy')).catch((error: unknown) => {
      if (!(error instanceof ServiceOperationFailure)) throw error;
    });
  },
  scope_child: () => ctx.cancellationScope((scope) => scope.child(child)),
});

/** Follows a case of races-v1.json: a cancellation before, in or after a race or a group. */
const raceFlow = defineWorkflow(
  'matrix.race',
  async (ctx, input: { wait?: 'timer' | 'activity' | 'child' | 'condition' | 'signal' | 'race' | 'group' | 'in_scope' | 'in_scope_plain' | 'scope' | 'scopes'; race: 'work' | 'condition' | 'signal' | 'child' | 'conditions' | 'children' | 'local' | 'locals' | 'local_condition' | 'local_failing' | 'local_odd'; attempts?: number; cleanup: keyof ReturnType<typeof steps> | 'nothing' | 'group' | 'selection' | 'child' | 'scope' | 'condition' | 'limit' | 'give_up' | 'give_up_in_shield' | 'returns' | 'continue' | 'uncaught' | 'own_error' | 'saga' | 'saga_refused'; parent?: string | undefined; ends?: 'returns' | 'own_error'; count?: number; pause?: number; label?: string; reads?: 'both' | 'last' }): Promise<string> => {
    let open = false;
    ctx.setQueryHandler(trace, () => ['replayed']);
    ctx.setSignalHandler(go, () => {
      open = true;
    });
    const isOpen = () => open;
    const races = {
      condition: () => ctx.race({ went: ctx.condition('go', isOpen), timeout: ctx.sleep(600) }),
      signal: () => ctx.race({ first: ctx.waitForSignal(arrive), second: ctx.waitForSignal(other) }),
      child: () => ctx.race({ work: ctx.child(child), timeout: ctx.sleep(600) }),
      conditions: () => ctx.all([ctx.condition('left', isOpen), ctx.condition('right', isOpen)]),
      children: () => ctx.all([ctx.child(child), ctx.child(child)]),
      work: () => ctx.activity(work, input.label ?? ''),
      local: () => ctx.localActivity(held, '1'),
      locals: async () => {
        for (let number = 1; number <= (input.count ?? 2); number++) {
          await ctx.localActivity(held, String(number));
          if (number === input.pause) await ctx.sleep(1);
        }
      },
      local_odd: async () => {
        const result = await ctx.localActivity(withActivityOptions(odd, { retryPolicy: { maxAttempts: input.attempts ?? 1 } }), 'odd').catch((error: unknown) => {
          if (!(error instanceof ActivityFailure)) throw error;
          console.log(`failure ${error.message} ${String(error.cause)}`);
        });
        if (result !== undefined) throw new TypeError('the workflow got a result that no payload can hold');
      },
      local_condition: async () => {
        await ctx.localActivity(held, '1');
        await ctx.condition('held', isOpen);
      },
      local_failing: async () => {
        await ctx.localActivity(held, 'fails').catch((error: unknown) => {
          if (error instanceof CancelledError) throw error;
        });
        await ctx.condition('held', isOpen);
      },
    };
    const waits = {
      timer: () => ctx.sleep(600),
      activity: () => ctx.activity(step, 'held'),
      child: () => ctx.child(child),
      condition: () => ctx.condition('go', isOpen),
      signal: () => ctx.waitForSignal(arrive),
      race: races.condition,
      group: () => ctx.all([ctx.activity(step, 'held'), ctx.sleep(600)]),
      in_scope: () => ctx.cancellationScope((scope) => scope.sleep(600)),
      in_scope_plain: () => ctx.cancellationScope((scope) => scope.sleep(600)),
      // The run's own cancellation arrives at the next step outside.
      scope: () => ctx.cancellationScope((scope) => scope.sleep(600).catch((error: unknown) => {
        if (!(error instanceof CancelledError)) throw error;
      })),
      scopes: async () => {
        await waits.scope();
        await giveUp(true);
      },
    };
    const giveUp = async (late = false): Promise<void> => {
      await ctx.cancellationScope(async (scope) => {
        try {
          if (late) await scope.condition('late', () => true);
          scope.cancel('too slow');
          await scope.sleep(600);
        } catch (error) {
          if (error instanceof CancelledError) return;
          throw error;
        }
        throw new Error("the wait in a cancelled scope wasn't interrupted");
      });
    };
    // The step that the cleanup takes before its activity.
    const tidy = {
      ...steps(ctx),
      give_up: () => giveUp(),
      give_up_in_shield: () => ctx.cancellationShield(() => giveUp()),
      nothing: async () => undefined,
      returns: async () => undefined,
      group: () => ctx.all([ctx.activity(step, 'tidy'), ctx.sleep(3)]),
      selection: () => ctx.race({ work: ctx.activity(step, 'tidy'), timeout: ctx.sleep(600) }),
      child: () => ctx.child(child),
      scope: () => ctx.cancellationScope((scope) => scope.activity(step, 'tidy')),
      condition: () => ctx.condition('tidy', isOpen),
      limit: async () => {
        if (await ctx.condition('tidy', () => false, { timeout: 6 })) throw new Error('a condition that is false was met');
      },
    };
    if (input.parent) {
      try {
        const { parent, ...own } = input;
        await ctx.child(raceFlow, { args: [own], workflowId: parent });
        return 'the child finished';
      } catch (error) {
        if (error instanceof ChildWorkflowFailure) return 'the child ended';
        throw error;
      }
    }
    // Mistakes in the code of a workflow for locals-v1.json. The worker fails the task because of them.
    const faults = {
      undeclared: async () => {
        await ctx.waitForSignal(undeclared);
        return 'returned';
      },
      unawaited: async () => {
        void ctx.sleep(600);
        return 'returned';
      },
      unwritable: () => ctx.activity(step, (() => 'a function') as unknown as string),
      left: async () => {
        void Promise.reject(new Error('left behind'));
        await ctx.sleep(600);
        return 'returned';
      },
      unread: async () => {
        await read();
        return faults.undeclared();
      },
    };
    const read = async () => ((await ctx.messageStream('inbox').receive(1))[0]!.args[0] as { label: string }).label;
    const interrupted = async (): Promise<string> => {
      const fault = process.env['FAULT'] as keyof typeof faults | 'unwritable_before' | undefined;
      const before = fault === 'unwritable_before' ? faults.unwritable() : undefined;
      if (input.reads) {
        const label = await read();
        if (input.reads === 'last') return label;
      }
      await (input.wait === undefined ? races[input.race]() : waits[input.wait]());
      if (before) return before;
      if (fault) return faults[fault as keyof typeof faults]();
      if (input.reads) return ctx.continueAsNew([{ ...input, reads: 'last' }]);
      await ctx.activity(afterwards, 'after');
      return 'returned';
    };
    const kind = (process.env['REPLAY_CLEANUP'] || input.cleanup) as typeof input.cleanup;
    if (kind === 'uncaught') return interrupted();
    if (kind === 'saga' || kind === 'saga_refused') {
      return ctx.saga().run(async (saga) => {
        if (kind === 'saga') saga.addCompensation(cleanupStep, '1', []);
        else saga.addCompensation(refuse, 'tidy');
        return interrupted();
      });
    }
    try {
      return await interrupted();
    } catch (error) {
      if (!(error instanceof CancelledError)) throw error;
      if (kind === 'continue') return ctx.continueAsNew([input]);
      if (kind === 'own_error') throw new Error('the card is closed', { cause: error });
      const cleanUp = async () => {
        await tidy[kind]();
        await ctx.activity(cleanupStep, '1', []);
      };
      await (input.wait === 'in_scope' ? ctx.cancellationShield(cleanUp) : cleanUp());
      if (kind === 'returns' || input.ends === 'returns') return 'returned';
      if (input.ends === 'own_error') throw new Error('the card is closed', { cause: error });
      throw error;
    }
  },
  { signals: [go, arrive, other], queries: [trace] },
);

/** Follows a case of refunds-v1.json: a cleanup that takes a while. */
const refundFlow = defineWorkflow(
  'matrix.refund',
  async (ctx, input: { by: 'client' | 'workflow' | 'update'; where: 'after' | 'inside' | 'open' | 'saga' | 'saga_waits' | 'member'; seconds: number[]; time: number; timer: number; local: boolean; once: boolean; beside: number; outer: boolean; silent: string }) => {
    const refunds = (at: WorkflowContext = ctx): Promise<void> =>
      ctx.cancellationShield(async () => {
        if (input.timer) await at.sleep(input.timer);
        for (const [number, seconds] of input.seconds.entries()) {
          const refunding = input.local ? at.localActivity(refund, String(number), seconds) : at.activity(input.once ? withActivityOptions(refund, { retryPolicy: { maxAttempts: 1 } }) : refund, String(number), seconds);
          await (input.beside ? at.all([refunding, at.sleep(input.beside)]) : refunding);
        }
      });
    const inScope = (at: WorkflowContext): Promise<void> =>
      at.cancellationScope(async (scope) => {
        ctx.setUpdateHandler(cancelScope, () => {
          scope.cancel('stop');
          return 'asked';
        });
        const cancel = () => (input.time === 0 ? scope.cancel('stop') : scope.cancel('stop', { cleanupTimeoutSeconds: input.time }));
        if (input.where === 'saga_waits') {
          await scope.saga().run(async (saga) => {
            for (const [number, seconds] of input.seconds.entries()) saga.addCompensation(refund, String(number), seconds);
            if (input.by === 'workflow') {
              await scope.sleep(2);
              cancel();
            }
            await scope.sleep(600);
          });
        }
        if (input.by === 'workflow') {
          if (input.silent) await scope.race({ silent: scope.activity(withActivityOptions(silent, { taskQueue: input.silent })), timer: scope.sleep(3) });
          else await scope.sleep(2);
          cancel();
        }
        if (input.where === 'open') await refunds();
        if (input.where === 'member') await refunds(scope);
        if (input.where === 'saga') {
          await scope
            .saga()
            .run(async (saga) => {
              for (const [number, seconds] of input.seconds.entries()) saga.addCompensation(refund, String(number), seconds);
              await scope.activity(refuse, 'step');
            })
            .catch((error: unknown) => {
              // The refunds are done, and the next step gets the cancellation.
              if (!(error instanceof ActivityFailure)) throw error;
            });
        }
        try {
          await scope.sleep(600);
        } catch (error) {
          if (input.where === 'inside' && error instanceof CancelledError) await refunds();
          throw error;
        }
      });
    try {
      await (input.outer ? ctx.cancellationScope((outer) => inScope(outer)) : inScope(ctx));
    } catch (error) {
      if (!(error instanceof CancelledError)) throw error;
      if (input.where === 'after') await refunds();
      if (input.by === 'client') throw error;
    }
    return ctx.activity(step, 'after');
  },
  { updates: [cancelScope] },
);

const programs = messages(sdk);
const random = randomPrograms(sdk);
const valueCases = values(sdk);
const unwritableCases = unwritable(sdk);
const reportCases = reports(sdk);
const misreadCases = misread(sdk);
const workflows = [flow, exitFlow, raceFlow, refundFlow, programs.workflow, random.workflow, child, refusing, ...children(sdk), handles(sdk), overlaps(sdk), awaits(sdk), kept(sdk), ...losers(sdk), checkpoints(sdk), conflicts(sdk), stepsBefore(sdk), layers(sdk), nested(sdk), outside(sdk), starts(sdk), unwritableCases.workflow, reportCases.workflow, ...valueCases.workflows, ...misreadCases.workflows];

if (process.env['REPLAY']) {
  const { replay_body: body } = JSON.parse(readFileSync(process.env['REPLAY'], 'utf8'));
  const recorded = workflows.find((one) => one.name === body.workflow.workflow_type);
  const { outcome, nondeterminism } = await replay(recorded as typeof raceFlow, body, recorded?.name === 'matrix.misread' ? { decodePayload: (payload) => fromEnvelope(payload, { longs: 'bigint' }) } : {});
  console.log(`replayed to ${outcome}`, nondeterminism ?? '');
  const closing = body.history_events.findLast(({ type }: { type: string }) => /^Workflow(Cancelled|Completed|ContinuedAsNew|Failed|TimedOut)$/.test(type));
  // Otherwise the Server closed the run, not the workflow.
  const closedItself = closing !== undefined && closing.payload.cancellation_cleanup?.outcome !== 'deadline_expired' && closing.payload.timeout_cleanup?.outcome !== 'expired';
  const ended = ['completed', 'continued', 'failed'].includes(outcome);
  if (ended || (!closedItself && outcome === 'open')) console.log('replay ok');
  else console.log(`history ends with ${closing?.type ?? 'an open run'}`);
  process.exit(0);
}

const cache = Number(process.env['CACHE_SIZE'] ?? '0');
const worker = new Worker({
  endpoint: process.env['DW_SERVER_URL'] as string,
  token: process.env['DW_AUTH_TOKEN'] as string,
  taskQueue: process.env['TASK_QUEUE'] as string,
  ...(process.env['WORKER_ID'] ? { workerId: process.env['WORKER_ID'] } : {}),
  workflows,
  activities: [
    ...programs.activities,
    random.activity,
    ...valueCases.activities,
    ...unwritableCases.activities,
    reportCases.activity,
    ...misreadCases.activities,
    implementActivity(step, async (_context, label) => label),
    implementActivity(cleanupStep, async (_context, label) => label),
    implementActivity(refund, async (_context, label, seconds) => {
      console.log(`refund ${label}`);
      await new Promise((resolve) => setTimeout(resolve, seconds * 1000));
      return label;
    }),
    implementActivity(refuse, async () => {
      throw ApplicationFailure.nonRetryable('the card is closed', 'RefundRefused');
    }),
    implementActivity(quick, async (_context, label) => label),
    implementActivity(odd, async (_context, label) => {
      console.log(`local ${label}`);
      return (() => 'a function') as unknown as string; // no payload can hold it
    }),
    implementActivity(held, async (context, label) => {
      console.log(`local ${label}`);
      const release = process.env['RELEASE'] as string;
      for (let beat = 0; !existsSync(release) && !existsSync(`${release}-${label}`); beat++) {
        if (process.env['BEATS'] && beat % 10 === 0) await context.heartbeat();
        await new Promise((resolve) => setTimeout(resolve, 50));
      }
      if (label === 'fails') throw ApplicationFailure.nonRetryable('it fails', 'MatrixFailure');
      return label;
    }),
    implementActivity(work, async (_context, label) => {
      console.log(`work ${label}`);
      await new Promise((resolve) => setTimeout(resolve, 5000));
      return label;
    }),
    implementActivity(failing, async () => {
      throw ApplicationFailure.nonRetryable('it fails', 'MatrixFailure');
    }),
  ],
  stickyCacheSize: cache,
  ...(process.env['READS'] ? { longs } : {}),
  pollTimeoutSeconds: Number(process.env['POLL_SECONDS'] ?? 2),
  ...(process.env['SHUTDOWN'] === 'default' ? {} : { activityShutdownGraceMs: Number(process.env['SHUTDOWN'] ?? 10) * 1000 }),
  logger: {
    warn: (message, fields) => console.error('warn', message, JSON.stringify(fields)),
    error: (message, fields) => console.error('error', message, JSON.stringify(fields)),
  },
});
const shutdown = new AbortController();
process.once('SIGTERM', () => shutdown.abort());
const running = worker.run({ signal: shutdown.signal });
console.log('ready');
await running;
