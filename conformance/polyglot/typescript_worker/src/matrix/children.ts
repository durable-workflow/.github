// The TypeScript side of the child workflow matrix (child-workflows/README.md):
// the child every parent starts, and a parent for the child of every runtime.

import { ApplicationFailure, ChildWorkflowFailure, defineSignal, defineWorkflow, type WorkflowContext } from '@durable-workflow/sdk';
import { type Fields, queues, type Runtime } from '../shared.ts';

const childFinish = defineSignal<[]>('child-finish');
const parentFinish = defineSignal<[]>('parent-finish');

const childQueues: Record<Runtime, string> = {
  go: queues.goWorkflow,
  php: 'polyglot-php',
  python: queues.pythonWorkflow,
  rust: queues.rustWorkflow,
  typescript: queues.typescriptWorkflow,
};

type ParentClosePolicy = 'abandon' | 'request_cancel' | 'request_cancellation' | 'terminate';

const closePolicies: Record<string, ParentClosePolicy> = {
  'close-abandon': 'abandon',
  'close-request_cancel': 'request_cancel',
  'close-request_cancellation': 'request_cancellation',
  'close-terminate': 'terminate',
};

const childWorkflow = defineWorkflow(
  'sample-app.child-matrix.typescript.child',
  async (ctx, input: string | { value: string; behavior: string }, requested: string = 'complete') => {
    // A Go parent sends one input record.
    const [value, behavior] = typeof input === 'string' ? [input, requested] : [input.value, input.behavior];
    let finished = false;
    ctx.setSignalHandler(childFinish, () => {
      finished = true;
    });
    switch (behavior) {
      case 'complete':
        break;
      case 'fail':
        throw new ApplicationFailure(`child-probe-failure: ${value}`, { type: 'ChildProbeFailure' });
      case 'wait':
      case 'abandon':
        await ctx.condition('child-finish', () => finished);
        break;
      default:
        // The cleanup cases record the committed cancellation context, which
        // the TypeScript SDK does not expose.
        throw new ApplicationFailure(`unsupported TypeScript child behavior ${JSON.stringify(behavior)}`);
    }
    return { value, runtime: 'typescript' };
  },
  { signals: [childFinish] },
);

/** Go workflow handlers take one input record. */
function childArguments(runtime: Runtime, value: string, behavior: string): unknown[] {
  return runtime === 'go' ? [{ value, behavior }] : [value, behavior];
}

/** Completes normally on `parent-finish`, with the child still open. */
async function closeWithOpenChild(ctx: WorkflowContext, runtime: Runtime, value: string, policy: ParentClosePolicy, closing: () => boolean): Promise<Fields> {
  const selected = await ctx.race({
    child: ctx.child(`sample-app.child-matrix.${runtime}.child`, {
      args: childArguments(runtime, value, policy === 'request_cancellation' ? 'cancel' : 'wait'),
      taskQueue: childQueues[runtime],
      parentClosePolicy: policy,
    }),
    close: ctx.condition('parent-finish', closing),
  });
  if (selected.key !== 'close') {
    throw new ApplicationFailure('The original parent-close signal must win the selection.');
  }
  return { parent_runtime: 'typescript', closed_with_open_child: true };
}

async function awaitChild(ctx: WorkflowContext, runtime: Runtime, value: string, behavior: string): Promise<Fields> {
  try {
    const result = await ctx.child(`sample-app.child-matrix.${runtime}.child`, {
      args: childArguments(runtime, value, behavior),
      taskQueue: childQueues[runtime],
    });
    return { parent_runtime: 'typescript', child_result: result };
  } catch (failure) {
    if (!(failure instanceof ChildWorkflowFailure)) {
      throw failure;
    }
    return {
      parent_runtime: 'typescript',
      child_failure: { type: 'ChildWorkflowFailed', message: failure.message, child_type: failure.workflowType },
    };
  }
}

const parentWorkflows = (Object.keys(childQueues) as Runtime[]).map((runtime) =>
  defineWorkflow(
    `sample-app.child-matrix.typescript.parent-${runtime}`,
    async (ctx, value: string, behavior: string = 'complete') => {
      let closing = false;
      ctx.setSignalHandler(parentFinish, () => {
        closing = true;
      });
      const policy = closePolicies[behavior];
      if (policy !== undefined) {
        return closeWithOpenChild(ctx, runtime, value, policy, () => closing);
      }
      if (!['complete', 'fail', 'wait'].includes(behavior)) {
        throw new ApplicationFailure(`unsupported TypeScript parent behavior ${JSON.stringify(behavior)}`);
      }
      return awaitChild(ctx, runtime, value, behavior);
    },
    { signals: [parentFinish] },
  ));

export const childWorkflows = [childWorkflow, ...parentWorkflows];
