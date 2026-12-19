// TypeScript workers for the polyglot TypeScript scenario.
//
// POLYGLOT_TYPESCRIPT_MODE=activity serves the binary echo activity on
// polyglot-to-typescript. POLYGLOT_TYPESCRIPT_MODE=workflow serves, on
// polyglot-typescript, a TypeScript PolyglotWorkflow that calls the Python
// tally and the Rust receipt, and one binary type round-trip per Go, PHP,
// Python, Rust and TypeScript echo activity.

import {
  ApplicationFailure,
  defineActivity,
  defineWorkflow,
  implementActivity,
  Worker,
  type WorkflowDefinition,
} from '@durable-workflow/sdk';
import {
  connection,
  type Fields,
  isRecord,
  names,
  nativeBinaryEvidence,
  nativeBinaryPayload,
  queues,
  roundtripWorkflow,
  type Runtime,
  sameValue,
  sdkPin,
  setting,
  typescriptAvroObservation,
  typescriptTargets,
} from './shared.ts';

const pin = sdkPin();
const observation = typescriptAvroObservation(pin);

const binaryEcho = implementActivity(names.typescriptEcho, (_ctx, value: unknown) => {
  const evidence = nativeBinaryEvidence(value, 'typescript');
  return { runtime: 'typescript', value, codec: observation, binary_evidence: evidence };
});

const defaultItems = [
  { quantity: 2, unit_price_cents: 1500 },
  { quantity: 1, unit_price_cents: 4200 },
];

const tally = defineActivity<[unknown[]], Fields>(names.pythonTally, { taskQueue: queues.pythonActivity });
const receipt = defineActivity<[Fields], Fields>(names.rustReceipt, { taskQueue: queues.rustActivity });

const polyglotWorkflow = defineWorkflow(names.typescriptPolyglotWorkflow, async (ctx, request: unknown) => {
  const fields = isRecord(request) ? request : {};
  const name = typeof fields['name'] === 'string' ? fields['name'] : 'Ada';
  const items = Array.isArray(fields['items']) ? fields['items'] : defaultItems;
  const calculation = await ctx.activity(tally, items);
  const formatted = await ctx.activity(receipt, {
    name,
    item_count: calculation['item_count'] ?? null,
    total_cents: calculation['total_cents'] ?? null,
    calculation_runtime: calculation['runtime'] ?? null,
  });
  const message = typeof formatted['message'] === 'string' ? formatted['message'] : 'receipt unavailable';
  return {
    workflow: 'PolyglotWorkflow',
    workflow_runtime: 'typescript',
    activity_runtimes: { calculation: calculation['runtime'] ?? null, receipt: formatted['runtime'] ?? null },
    task_queues: { workflow: queues.typescriptWorkflow, python_activity: queues.pythonActivity, rust_activity: queues.rustActivity },
    request: { name, items },
    python_calculation: calculation,
    rust_receipt: formatted,
    summary: `TypeScript orchestrated a Python order calculation and a Rust receipt: ${message}`,
    codec: observation,
  };
});

function typeRoundtrip(target: Runtime): WorkflowDefinition<[Fields], Fields> {
  const { activity, taskQueue } = typescriptTargets[target];
  const echo = defineActivity<[Fields], Fields>(activity, { taskQueue });
  return defineWorkflow(roundtripWorkflow('typescript', target), async (ctx, payload: Fields) => {
    const wire = nativeBinaryPayload(payload);
    const result = await ctx.activity(echo, wire);
    const workflowEvidence = nativeBinaryEvidence(result['value'], 'typescript');
    if (!sameValue(result['value'], wire)) {
      throw ApplicationFailure.nonRetryable(`the ${String(result['runtime'])} echo changed the value`, 'PolyglotValueChanged');
    }
    const activityEvidence = result['binary_evidence'] ?? null;
    return {
      workflow_runtime: 'typescript',
      activity_runtime: result['runtime'] ?? null,
      input: payload,
      echo: { ...result, value: payload, binary_evidence: activityEvidence },
      value_unchanged: true,
      binary_evidence: { activity: activityEvidence, workflow: workflowEvidence },
      codec: observation,
    };
  });
}

const logger = {
  info: (message: string, fields?: Record<string, unknown>) => console.log(message, JSON.stringify(fields ?? {})),
  warn: (message: string, fields?: Record<string, unknown>) => console.error(message, JSON.stringify(fields ?? {})),
  error: (message: string, fields?: Record<string, unknown>) => console.error(message, JSON.stringify(fields ?? {})),
};

const mode = setting('POLYGLOT_TYPESCRIPT_MODE', 'workflow');
const common = { ...connection, logger, pollTimeoutSeconds: 5 };
let worker: Worker;
if (mode === 'activity') {
  worker = new Worker({ ...common, taskQueue: queues.typescriptActivity, workerId: 'typescript-activity-worker', activities: [binaryEcho] });
} else if (mode === 'workflow') {
  const targets: Runtime[] = ['go', 'php', 'python', 'rust', 'typescript'];
  worker = new Worker({
    ...common,
    taskQueue: queues.typescriptWorkflow,
    workerId: 'typescript-workflow-worker',
    workflows: [polyglotWorkflow, ...targets.map(typeRoundtrip)],
  });
} else {
  throw new Error(`unknown POLYGLOT_TYPESCRIPT_MODE ${JSON.stringify(mode)}; expected workflow or activity`);
}

const shutdown = new AbortController();
process.once('SIGTERM', () => shutdown.abort());
process.once('SIGINT', () => shutdown.abort());
console.log(`polyglot typescript ${mode} worker starting: id=${worker.workerId} queue=${worker.taskQueue} sdk=${pin.package}@${pin.version} integrity=${pin.integrity}`);
await worker.run({ signal: shutdown.signal });
