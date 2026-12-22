// The TypeScript side of the update matrix (updates/README.md): the workflow
// every client updates, and the client that updates every workflow.

import { ApplicationFailure, Client, defineQuery, defineSignal, defineUpdate, defineWorkflow } from '@durable-workflow/sdk';
import { connection, type Fields } from '../shared.ts';

type UpdateRequest = Fields & { request_id: string; value: string; delta?: number };

const finish = defineSignal<[]>('updates-finish');
const echo = defineUpdate<[UpdateRequest], Fields>('echo');
const validatedEcho = defineUpdate<[UpdateRequest], Fields>('validated-echo');
const increment = defineUpdate<[UpdateRequest], Fields>('increment');
const counterQuery = defineQuery<[], Fields>('counter');

export const updatesWorkflow = defineWorkflow(
  'polyglot.typescript.updates',
  async (ctx, request: string) => {
    let finished = false;
    let counter = 0;
    const mutations: string[] = [];
    const state = () => ({ counter, mutations: [...mutations] });
    const answer = (update: UpdateRequest) => ({ handler_runtime: 'typescript', request: update });

    ctx.setSignalHandler(finish, () => {
      finished = true;
    });
    ctx.setQueryHandler(counterQuery, state);
    ctx.setUpdateHandler(echo, answer);
    ctx.setUpdateHandler(
      validatedEcho,
      (update) => {
        if (update.value !== 'hello') {
          // The runner fails if a refused request reaches this handler.
          console.error(`Rejected update reached echo handler: ${update.request_id}`);
        }
        return answer(update);
      },
      {
        validator: (update) => {
          if (update.value !== 'hello') {
            throw new ApplicationFailure('The TypeScript echo validator requires hello.');
          }
          // The runner reads this approval from the worker's log.
          console.error(`Echo validator approved ${update.request_id}`);
        },
      },
    );
    ctx.setUpdateHandler(increment, (update) => {
      if (update.delta === undefined) {
        throw new ApplicationFailure('increment requires a delta');
      }
      counter += update.delta;
      mutations.push(update.request_id);
      return { ...answer(update), state: state() };
    });

    await ctx.condition('updates-finish', () => finished);
    return { workflow_runtime: 'typescript', request, state: state() };
  },
  { signals: [finish], queries: [counterQuery], updates: [echo, validatedEcho, increment], updateValidators: [validatedEcho] },
);

/** Sends one update with the published client: <workflow-id> <request-id> <update-name> [delta]. */
export async function runUpdateClient(args: readonly string[]): Promise<void> {
  const [workflowId, requestId, name, delta] = args;
  if (workflowId === undefined || requestId === undefined || name === undefined || args.length > 4) {
    throw new Error('usage: <workflow-id> <request-id> <update-name> [delta]');
  }
  if (delta !== undefined && !/^\d+$/.test(delta)) {
    // The client's refusal error has no run id or HTTP status, which the
    // rejection check compares (see updates/README.md).
    throw new Error(`unsupported TypeScript update client argument ${JSON.stringify(delta)}`);
  }
  const request = {
    caller: 'typescript',
    request_id: requestId,
    value: 'hello',
    nested: { enabled: true, count: 42 },
    ...(delta === undefined ? {} : { delta: Number(delta) }),
  };
  const handle = new Client(connection).handle(workflowId);
  const result = await handle.update(name, [request], { requestId, signal: AbortSignal.timeout(90_000) });
  console.log(JSON.stringify({ caller: 'typescript', request_id: requestId, result }));
}
