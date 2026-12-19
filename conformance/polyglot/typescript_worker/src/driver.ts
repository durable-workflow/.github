// The TypeScript client for the polyglot TypeScript scenario.
//
// It waits for every worker the scenario needs and checks each one's
// advertised runtime and SDK version, then runs every direction:
//
//   - the TypeScript client starts the PHP polyglot.PolyglotWorkflow and the
//     TypeScript polyglot.typescript.PolyglotWorkflow (TypeScript workflow,
//     Python tally, Rust receipt) and checks both results exactly;
//   - the Python client's run of the TypeScript PolyglotWorkflow, which the
//     runner passes in POLYGLOT_PYTHON_CLIENT_RESULT, is checked again here;
//   - TypeScript workflows call the Go, PHP, Python, Rust and TypeScript echo
//     activities, and Go, PHP, Python and Rust workflows call the TypeScript
//     echo activity, each with the type payload plus a native bytes field.
//
// It prints one JSON document with every direction and exits non-zero if any
// direction failed.

import { randomUUID } from 'node:crypto';
import { Client } from '@durable-workflow/sdk';
import {
  connection,
  type Fields,
  isRecord,
  names,
  peerRuntimes,
  queues,
  required,
  roundtripWorkflow,
  type Runtime,
  sameValue,
  sdkPin,
  typescriptTargets,
} from './shared.ts';

const pin = sdkPin();
const client = new Client(connection);
const FINGERPRINT = 'e2a33dff55802237';
const RESULT_TIMEOUT_MS = 240_000;
const WORKER_TIMEOUT_MS = 120_000;

const expectedVersions: Record<Runtime, string> = {
  go: required('DURABLE_WORKFLOW_GO_SDK_VERSION'),
  php: required('DURABLE_WORKFLOW_PHP_SDK_VERSION'),
  python: required('DURABLE_WORKFLOW_PYTHON_SDK_VERSION'),
  rust: required('DURABLE_WORKFLOW_RUST_SDK_VERSION'),
  typescript: pin.version,
};

/** Each runtime's Avro implementation as its echo activity reports it. */
const codecPackages: Record<Runtime, string> = {
  go: 'go.durable-workflow.com/sdk',
  php: 'apache/avro',
  python: 'fastavro',
  rust: 'apache-avro',
  typescript: '@durable-workflow/sdk',
};

/** How each runtime holds the fixture's bytes and its UTF-8 text. */
const nativeTypes: Record<Runtime, [string, string]> = {
  go: ['[]byte', 'string'],
  php: ['AvroBinaryValue', 'string'],
  python: ['bytes', 'str'],
  rust: ['AvroValue::Bytes', 'String'],
  typescript: ['Uint8Array', 'string'],
};

const workflowQueues: Record<Runtime, string> = {
  go: queues.goWorkflow,
  php: queues.phpWorkflow,
  python: queues.pythonWorkflow,
  rust: queues.rustWorkflow,
  typescript: queues.typescriptWorkflow,
};

const echoActivities = typescriptTargets;

interface WorkerRequirement {
  runtime: Runtime;
  taskQueue: string;
  workflowType?: string;
  activityType?: string;
}

const featuredRequest = {
  name: 'Ada',
  items: [
    { quantity: 2, unit_price_cents: 1500 },
    { quantity: 1, unit_price_cents: 4200 },
  ],
};

function typeMatrixPayload(): Fields {
  return {
    string_non_ascii: 'hello, こんにちは, café',
    integer: 42,
    float: 3.14159,
    boolean: true,
    null_value: null,
    mixed_list: ['text', 7, 2.5, false, null, { nested: 'map' }],
    nested_map: { outer: { inner: [1, 'two', null], flag: true } },
    timestamp: '2026-05-17T00:00:00Z',
    binary_base64: 'cG9seWdsb3QtYmluYXJ5AP8B',
    binary_text: 'polyglot-binary',
  };
}

function check(condition: boolean, message: string, detail?: unknown): asserts condition {
  if (!condition) {
    throw new Error(detail === undefined ? message : `${message}: ${JSON.stringify(detail)}`);
  }
}

function record(value: unknown, what: string): Fields {
  check(isRecord(value), `${what} is not a map`, value);
  return value;
}

function semanticVersion(value: unknown): string | null {
  if (typeof value !== 'string') {
    return null;
  }
  return /\b\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\b/.exec(value)?.[0] ?? null;
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForWorker(requirement: WorkerRequirement): Promise<Fields> {
  const deadline = Date.now() + WORKER_TIMEOUT_MS;
  let lastError: unknown = null;
  while (Date.now() < deadline) {
    try {
      const answer = await client.transport.request<Fields>('list workers', `/workers?task_queue=${encodeURIComponent(requirement.taskQueue)}`, { plane: 'control' });
      const workers = Array.isArray(answer['workers']) ? answer['workers'].filter(isRecord) : [];
      const match = workers.find((worker) =>
        worker['runtime'] === requirement.runtime &&
        worker['status'] !== 'stale' &&
        (requirement.workflowType === undefined || (Array.isArray(worker['supported_workflow_types']) && worker['supported_workflow_types'].includes(requirement.workflowType))) &&
        (requirement.activityType === undefined || (Array.isArray(worker['supported_activity_types']) && worker['supported_activity_types'].includes(requirement.activityType))),
      );
      if (match !== undefined) {
        const advertised = match['sdk_version'] ?? null;
        const expected = expectedVersions[requirement.runtime];
        // The TypeScript worker does not send sdk_version at registration, so
        // its pinned build is checked through the commit and tarball hash
        // every TypeScript echo reports instead (see checkCodec).
        const advertises = advertised !== null && advertised !== '';
        check(
          !advertises || semanticVersion(advertised) === expected,
          `the ${requirement.runtime} worker on ${requirement.taskQueue} advertised SDK ${JSON.stringify(advertised)}; expected ${expected}`,
        );
        check(advertises || requirement.runtime === 'typescript', `the ${requirement.runtime} worker on ${requirement.taskQueue} advertised no SDK version`);
        return {
          runtime: requirement.runtime,
          task_queue: requirement.taskQueue,
          handler: requirement.workflowType ?? requirement.activityType ?? null,
          worker_id: match['worker_id'] ?? null,
          sdk_version: advertised,
          expected_sdk_version: expected,
          ...(requirement.runtime === 'typescript' ? { sdk_commit: pin.commit, sdk_tarball_sha256: pin.tarball_sha256 } : {}),
        };
      }
    } catch (error) {
      if (error instanceof Error && error.message.includes('advertised')) {
        throw error;
      }
      lastError = error;
    }
    await sleep(1000);
  }
  throw new Error(`no ${requirement.runtime} worker registered ${requirement.workflowType ?? requirement.activityType} on ${requirement.taskQueue} within ${WORKER_TIMEOUT_MS / 1000}s${lastError === null ? '' : `: ${String(lastError)}`}`);
}

async function runWorkflow(workflowType: string, taskQueue: string, input: unknown, prefix: string): Promise<{ workflowId: string; runId: string | null; result: unknown }> {
  const workflowId = `${prefix}-${randomUUID().slice(0, 8)}`;
  const handle = await client.start(workflowType, { workflowId, taskQueue, args: [input], duplicatePolicy: 'fail' });
  const result = await handle.result({ pollIntervalMs: 500, signal: AbortSignal.timeout(RESULT_TIMEOUT_MS) });
  return { workflowId, runId: handle.runId, result };
}

/** The same checks polyglot_workflow_smoke.py applies to the PHP PolyglotWorkflow. */
function checkFeatured(value: unknown, workflowRuntime: Runtime, workflowQueue: string): Fields {
  const result = record(value, 'PolyglotWorkflow result');
  check(result['workflow'] === 'PolyglotWorkflow' && result['workflow_runtime'] === workflowRuntime, `PolyglotWorkflow did not report the ${workflowRuntime} workflow runtime`, result);
  check(sameValue(result['activity_runtimes'], { calculation: 'python', receipt: 'rust' }), 'PolyglotWorkflow did not report both activity runtimes', result);
  check(
    sameValue(result['task_queues'], { workflow: workflowQueue, python_activity: queues.pythonActivity, rust_activity: queues.rustActivity }),
    'PolyglotWorkflow task queue routing changed',
    result,
  );
  check(sameValue(result['request'], featuredRequest), 'PolyglotWorkflow request changed across the service boundary', result);
  const calculation = record(result['python_calculation'], 'python_calculation');
  check(calculation['runtime'] === 'python' && calculation['operation'] === 'calculate_order_total', 'Python activity evidence is incomplete', calculation);
  check(calculation['item_count'] === 2 && calculation['total_cents'] === 7200, 'Python calculation is incorrect', calculation);
  const receipt = record(result['rust_receipt'], 'rust_receipt');
  check(receipt['runtime'] === 'rust' && receipt['operation'] === 'format_receipt', 'Rust activity evidence is incomplete', receipt);
  check(receipt['calculation_runtime'] === 'python', 'the Python result did not reach Rust', receipt);
  check(receipt['display_total'] === '$72.00' && receipt['message'] === 'Ada: 2 items total $72.00', 'Rust receipt is incorrect', receipt);
  check(typeof result['summary'] === 'string' && result['summary'].includes(receipt['message']), 'PolyglotWorkflow did not combine both activity outputs', result);
  return result;
}

function checkCodec(value: unknown, runtime: Runtime): Fields {
  const codec = record(value, `${runtime} codec observation`);
  check(
    codec['codec'] === 'avro' && codec['package'] === codecPackages[runtime] && codec['schema'] === 'durable_workflow.protocol.Value' &&
      codec['fingerprint'] === FINGERPRINT && codec['framing'] === 'single_object',
    `the ${runtime} echo did not report Avro single-object framing with fingerprint ${FINGERPRINT}`,
    codec,
  );
  check(typeof codec['version'] === 'string' && codec['version'] !== '', `the ${runtime} echo reported no codec version`, codec);
  if (runtime === 'go') {
    check(codec['version'] === expectedVersions.go, 'the Go echo ran another Go SDK', codec);
  }
  if (runtime === 'typescript') {
    check(
      codec['version'] === pin.version && codec['commit'] === pin.commit && codec['tarball_sha256'] === pin.tarball_sha256,
      'the TypeScript echo ran another SDK build than the pinned tarball',
      codec,
    );
  }
  return codec;
}

function checkEvidence(value: unknown, boundary: string, runtime: Runtime, payload: Fields): Fields {
  const evidence = record(value, `${boundary} binary evidence`);
  const [nativeType, textType] = nativeTypes[runtime];
  const expected = {
    runtime,
    native_type: nativeType,
    base64: payload['binary_base64'],
    byte_length: 18,
    matches_expected: true,
    text_type: textType,
    text_value: payload['binary_text'],
    text_and_bytes_distinct: true,
  };
  check(sameValue(evidence, expected), `the ${boundary} (${runtime}) native bytes evidence changed`, evidence);
  return evidence;
}

function checkRoundtrip(value: unknown, workflowRuntime: Runtime, activityRuntime: Runtime, payload: Fields): Fields {
  const result = record(value, 'round-trip result');
  check(result['workflow_runtime'] === workflowRuntime, 'workflow runtime mismatch', result);
  check(result['activity_runtime'] === activityRuntime, 'activity runtime mismatch', result);
  check(sameValue(result['input'], payload), 'the workflow input changed', result['input']);
  const echo = record(result['echo'], 'echo');
  check(echo['runtime'] === activityRuntime, 'the echo reported another runtime', echo);
  check(sameValue(echo['value'], payload), 'the echoed value changed', echo['value']);
  if (workflowRuntime === 'typescript' || workflowRuntime === 'go') {
    // These workflows compare the activity's echoed record, bytes included,
    // with what they sent before replacing it with the original payload.
    check(result['value_unchanged'] === true, 'the workflow did not confirm the echoed value was unchanged', result);
  }
  const codec = checkCodec(echo['codec'], activityRuntime);
  const evidence = record(result['binary_evidence'], 'binary_evidence');
  return {
    codec_observation: codec,
    native_binary_evidence: {
      activity: checkEvidence(evidence['activity'], 'activity', activityRuntime, payload),
      workflow: checkEvidence(evidence['workflow'], 'workflow', workflowRuntime, payload),
    },
  };
}

interface Direction {
  direction: string;
  status: 'passed' | 'failed';
  [key: string]: unknown;
}

const directions: Direction[] = [];

async function direction(name: string, body: () => Promise<Fields>): Promise<void> {
  try {
    directions.push({ direction: name, status: 'passed', ...(await body()) });
  } catch (error) {
    directions.push({ direction: name, status: 'failed', error: error instanceof Error ? error.message : String(error) });
  }
}

const requirements: WorkerRequirement[] = [
  { runtime: 'php', taskQueue: queues.phpWorkflow, workflowType: names.phpPolyglotWorkflow },
  { runtime: 'php', taskQueue: queues.phpWorkflow, workflowType: roundtripWorkflow('php', 'typescript') },
  { runtime: 'typescript', taskQueue: queues.typescriptWorkflow, workflowType: names.typescriptPolyglotWorkflow },
  { runtime: 'typescript', taskQueue: queues.typescriptActivity, activityType: names.typescriptEcho },
  { runtime: 'python', taskQueue: queues.pythonActivity, activityType: names.pythonTally },
  { runtime: 'rust', taskQueue: queues.rustActivity, activityType: names.rustReceipt },
  ...peerRuntimes.map((runtime): WorkerRequirement => ({ runtime, taskQueue: workflowQueues[runtime], workflowType: roundtripWorkflow(runtime, 'typescript') })),
  ...(['go', 'php', 'python', 'rust', 'typescript'] as Runtime[]).flatMap((runtime): WorkerRequirement[] => [
    { runtime: 'typescript', taskQueue: queues.typescriptWorkflow, workflowType: roundtripWorkflow('typescript', runtime) },
    { runtime, taskQueue: echoActivities[runtime].taskQueue, activityType: echoActivities[runtime].activity },
  ]),
];

let readiness: Fields[] = [];
let readinessError: string | null = null;
try {
  readiness = await Promise.all(requirements.map(waitForWorker));
} catch (error) {
  readinessError = error instanceof Error ? error.message : String(error);
}

if (readinessError === null) {
  await direction('typescript_client_to_php_workflow', async () => {
    const run = await runWorkflow(names.phpPolyglotWorkflow, queues.phpWorkflow, featuredRequest, 'polyglot-ts-client-php');
    return {
      client_runtime: 'typescript', workflow_runtime: 'php', workflow_id: run.workflowId, run_id: run.runId,
      result: checkFeatured(run.result, 'php', queues.phpWorkflow),
    };
  });

  await direction('typescript_client_to_typescript_workflow', async () => {
    const run = await runWorkflow(names.typescriptPolyglotWorkflow, queues.typescriptWorkflow, featuredRequest, 'polyglot-ts-client-ts');
    const result = checkFeatured(run.result, 'typescript', queues.typescriptWorkflow);
    return {
      client_runtime: 'typescript', workflow_runtime: 'typescript', activity_runtimes: { calculation: 'python', receipt: 'rust' },
      workflow_id: run.workflowId, run_id: run.runId, result,
    };
  });

  await direction('python_client_to_typescript_workflow', async () => {
    const reported = JSON.parse(required('POLYGLOT_PYTHON_CLIENT_RESULT')) as unknown;
    const scenario = record(reported, 'Python client result');
    check(scenario['status'] === 'passed', 'the Python client run failed', scenario);
    check(scenario['client_runtime'] === 'python' && scenario['workflow_type'] === names.typescriptPolyglotWorkflow, 'the Python client ran another workflow', scenario);
    const result = checkFeatured(scenario['result'], 'typescript', queues.typescriptWorkflow);
    return {
      client_runtime: 'python', workflow_runtime: 'typescript', workflow_id: scenario['workflow_id'] ?? null, run_id: scenario['run_id'] ?? null,
      python_sdk_version: scenario['python_sdk_version'] ?? null, result,
    };
  });

  const pairs: [Runtime, Runtime][] = [
    ...(['go', 'php', 'python', 'rust', 'typescript'] as Runtime[]).map((runtime): [Runtime, Runtime] => ['typescript', runtime]),
    ...peerRuntimes.map((runtime): [Runtime, Runtime] => [runtime, 'typescript']),
  ];
  for (const [workflowRuntime, activityRuntime] of pairs) {
    await direction(`${workflowRuntime}_to_${activityRuntime}`, async () => {
      const payload = typeMatrixPayload();
      const workflowType = roundtripWorkflow(workflowRuntime, activityRuntime);
      const run = await runWorkflow(workflowType, workflowQueues[workflowRuntime], payload, `polyglot-ts-types-${workflowRuntime}-${activityRuntime}`);
      return {
        workflow_type: workflowType, workflow_runtime: workflowRuntime, activity_runtime: activityRuntime,
        workflow_id: run.workflowId, run_id: run.runId, cases: Object.keys(payload).sort(),
        ...checkRoundtrip(run.result, workflowRuntime, activityRuntime, payload),
      };
    });
  }
}

const failed = readinessError !== null || directions.some((entry) => entry.status === 'failed');
console.log(JSON.stringify({
  scenario: 'typescript-polyglot',
  status: failed ? 'failed' : 'passed',
  server_artifact: process.env['DURABLE_SERVER_IMAGE'] ?? null,
  typescript_sdk: pin,
  sdk_versions: expectedVersions,
  readiness_error: readinessError,
  worker_readiness: readiness,
  direction_count: directions.length,
  directions,
}, null, 2));
process.exitCode = failed ? 1 : 0;
