// The TypeScript side of the timer matrix (timers/README.md). A cancelled
// timer throws CancelledError, which these workflows let end the run.

import { defineWorkflow, type WorkflowContext } from '@durable-workflow/sdk';
import { setting } from '../shared.ts';

const concurrentSeconds = [60, 30, 45];

const timerWorkflow = defineWorkflow('polyglot.typescript.timer', async (ctx, request: string) => {
  await ctx.sleep(30);
  return { workflow_runtime: 'typescript', request, timer_seconds: 30 };
});

const concurrentTimersWorkflow = defineWorkflow('polyglot.typescript.concurrent-timers', async (ctx, request: string) => {
  await ctx.all(concurrentSeconds.map((seconds) => ctx.sleep(seconds)));
  return { workflow_runtime: 'typescript', request, timer_seconds: concurrentSeconds };
});

type Selected = { revision: string; version: number; delays: number[] };
type TimerApplication = (ctx: WorkflowContext, delays: number[]) => Promise<Selected>;

/** The authored helper of each revision. POLYGLOT_TIMER_APPLICATION selects one before the worker starts. */
const applications: Record<string, TimerApplication> = {
  v1: async (ctx, delays) => ({ revision: 'v1', version: await ctx.getVersion('sample-timer-application', 1, 1), delays }),
  v2: async (ctx, delays) => {
    const version = await ctx.getVersion('sample-timer-application', 1, 2);
    return { revision: 'v2', version, delays: version === 2 ? delays.map((seconds) => seconds + 15) : delays };
  },
};

function selectedApplication(): TimerApplication {
  const revision = setting('POLYGLOT_TIMER_APPLICATION', 'v2');
  const application = applications[revision];
  if (application === undefined) {
    throw new Error(`unknown POLYGLOT_TIMER_APPLICATION ${JSON.stringify(revision)}`);
  }
  return application;
}

const application = selectedApplication();

const upgradeTimerWorkflow = defineWorkflow('polyglot.typescript.upgrade-timer', async (ctx, request: string) => {
  const { revision, version, delays } = await application(ctx, [30]);
  const [seconds = 0] = delays;
  await ctx.sleep(seconds);
  return { workflow_runtime: 'typescript', request, application_revision: revision, version, timer_seconds: seconds };
});

const upgradeConcurrentTimersWorkflow = defineWorkflow('polyglot.typescript.upgrade-concurrent-timers', async (ctx, request: string) => {
  const { revision, version, delays } = await application(ctx, concurrentSeconds);
  await ctx.all(delays.map((seconds) => ctx.sleep(seconds)));
  return { workflow_runtime: 'typescript', request, application_revision: revision, version, timer_seconds: delays };
});

export const timerWorkflows = [timerWorkflow, concurrentTimersWorkflow, upgradeTimerWorkflow, upgradeConcurrentTimersWorkflow];
