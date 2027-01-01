// Names, queues and checks shared by the TypeScript workers and the driver.

import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { decodeBase64, encodeBase64, VALUE_SCHEMA_FINGERPRINT } from '@durable-workflow/sdk';

export function setting(name: string, fallback: string): string {
  const value = process.env[name]?.trim();
  return value === undefined || value === '' ? fallback : value;
}

export function required(name: string): string {
  const value = process.env[name]?.trim();
  if (value === undefined || value === '') {
    throw new Error(`Set ${name} before starting the TypeScript polyglot process.`);
  }
  return value;
}

export const connection = {
  endpoint: setting('DURABLE_WORKFLOW_SERVER_URL', 'http://server:8080'),
  token: setting('DURABLE_WORKFLOW_AUTH_TOKEN', 'test-token'),
  namespace: setting('DURABLE_WORKFLOW_NAMESPACE', 'default'),
};

export const queues = {
  /** TypeScript workflows. */
  typescriptWorkflow: setting('POLYGLOT_TYPESCRIPT_TASK_QUEUE', 'polyglot-typescript'),
  /** The TypeScript binary echo activity. */
  typescriptActivity: setting('POLYGLOT_TO_TYPESCRIPT_TASK_QUEUE', 'polyglot-to-typescript'),
  /** The PHP featured PolyglotWorkflow and the PHP-to-TypeScript round-trip. */
  phpWorkflow: setting('POLYGLOT_WORKFLOW_TASK_QUEUE', 'polyglot-workflow'),
  pythonWorkflow: setting('POLYGLOT_PY_TASK_QUEUE', 'polyglot-python'),
  rustWorkflow: setting('POLYGLOT_RUST_TASK_QUEUE', 'polyglot-rust'),
  goWorkflow: setting('POLYGLOT_GO_TASK_QUEUE', 'polyglot-go'),
  /** Go, PHP, Python and Rust activities. */
  goActivity: setting('POLYGLOT_TO_GO_TASK_QUEUE', 'polyglot-to-go'),
  phpActivity: setting('POLYGLOT_PY2PHP_TASK_QUEUE', 'polyglot-python-to-php'),
  pythonActivity: setting('POLYGLOT_PHP2PY_TASK_QUEUE', 'polyglot-php-to-python'),
  rustActivity: setting('POLYGLOT_TO_RUST_TASK_QUEUE', 'polyglot-to-rust'),
};

export const names = {
  phpPolyglotWorkflow: 'polyglot.PolyglotWorkflow',
  typescriptPolyglotWorkflow: 'polyglot.typescript.PolyglotWorkflow',
  pythonTally: 'polyglot.php-to-python.tally',
  rustReceipt: 'polyglot.php-to-rust.receipt',
  typescriptEcho: 'polyglot.to-typescript.binary-echo',
};

export type Runtime = 'go' | 'php' | 'python' | 'rust' | 'typescript';
export const peerRuntimes: readonly Runtime[] = ['go', 'php', 'python', 'rust'];

/** The activity each TypeScript round-trip workflow calls, and its queue. */
export const typescriptTargets: Record<Runtime, { activity: string; taskQueue: string }> = {
  go: { activity: 'polyglot.typescript-to-go.binary-echo', taskQueue: queues.goActivity },
  php: { activity: 'polyglot.typescript-to-php.binary-echo', taskQueue: queues.phpActivity },
  python: { activity: 'polyglot.typescript-to-python.binary-echo', taskQueue: queues.pythonActivity },
  rust: { activity: 'polyglot.typescript-to-rust.binary-echo', taskQueue: queues.rustActivity },
  typescript: { activity: names.typescriptEcho, taskQueue: queues.typescriptActivity },
};

export function roundtripWorkflow(workflowRuntime: Runtime, activityRuntime: Runtime): string {
  return `polyglot.${workflowRuntime}-to-${activityRuntime}.binary-type-roundtrip`;
}

/** The npm release of @durable-workflow/sdk the image installed, as package-lock.json records it. */
export interface SdkPin {
  package: string;
  version: string;
  resolved: string;
  integrity: string;
}

export function sdkPin(): SdkPin {
  const root = new URL('..', import.meta.url);
  const manifest = JSON.parse(readFileSync(new URL('package.json', root), 'utf8')) as { dependencies: Record<string, string> };
  const lock = JSON.parse(readFileSync(new URL('package-lock.json', root), 'utf8')) as { packages: Record<string, { version: string; resolved: string; integrity: string }> };
  const locked = lock.packages['node_modules/@durable-workflow/sdk'];
  const pinned = manifest.dependencies['@durable-workflow/sdk'];
  const installed = createRequire(import.meta.url)('@durable-workflow/sdk/package.json') as { name: string; version: string };
  const pin: SdkPin = {
    package: installed.name,
    version: installed.version,
    resolved: locked?.resolved ?? '',
    integrity: locked?.integrity ?? '',
  };
  if (
    pinned === undefined || !/^\d+\.\d+\.\d+$/.test(pinned) || locked?.version !== pinned ||
    installed.name !== '@durable-workflow/sdk' || installed.version !== pinned ||
    // use_sdk.py puts the tarball of an unpublished version next to the manifest.
    ![`https://registry.npmjs.org/@durable-workflow/sdk/-/sdk-${pinned}.tgz`, `file:durable-workflow-sdk-${pinned}.tgz`].includes(pin.resolved) || !pin.integrity.startsWith('sha512-')
  ) {
    throw new Error(`the installed ${installed.name}@${installed.version} is not the pinned version ${JSON.stringify({ pinned, locked })}`);
  }
  return pin;
}

export function typescriptAvroObservation(pin: SdkPin): Record<string, string> {
  return {
    codec: 'avro',
    implementation: pin.package,
    package: pin.package,
    version: pin.version,
    integrity: pin.integrity,
    schema: 'durable_workflow.protocol.Value',
    fingerprint: VALUE_SCHEMA_FINGERPRINT,
    framing: 'single_object',
  };
}

export type Fields = Record<string, unknown>;

export function isRecord(value: unknown): value is Fields {
  return value !== null && typeof value === 'object' && !Array.isArray(value) && !(value instanceof Uint8Array);
}

function sameBytes(left: Uint8Array, right: Uint8Array): boolean {
  return left.length === right.length && left.every((byte, index) => byte === right[index]);
}

/** Structural equality over decoded payload values: bytes, arrays, maps and primitives. */
export function sameValue(left: unknown, right: unknown): boolean {
  if (left instanceof Uint8Array || right instanceof Uint8Array) {
    return left instanceof Uint8Array && right instanceof Uint8Array && sameBytes(left, right);
  }
  if (Array.isArray(left) || Array.isArray(right)) {
    return Array.isArray(left) && Array.isArray(right) && left.length === right.length &&
      left.every((item, index) => sameValue(item, right[index]));
  }
  if (isRecord(left) || isRecord(right)) {
    if (!isRecord(left) || !isRecord(right)) {
      return false;
    }
    const keys = Object.keys(left).sort();
    const other = Object.keys(right).sort();
    return keys.length === other.length && keys.every((key, index) => key === other[index] && sameValue(left[key], right[key]));
  }
  return Object.is(left, right);
}

/** The type payload plus `binary_native`, the fixture's bytes as a native Uint8Array. */
export function nativeBinaryPayload(payload: Fields): Fields {
  const encoded = payload['binary_base64'];
  const text = payload['binary_text'];
  if (typeof encoded !== 'string' || typeof text !== 'string') {
    throw new TypeError('binary_base64 and binary_text must be strings');
  }
  const bytes = decodeBase64(encoded);
  if (sameBytes(bytes, new TextEncoder().encode(text))) {
    throw new TypeError('the binary fixture must be distinct from its UTF-8 text companion');
  }
  return { ...payload, binary_native: bytes };
}

/** Evidence that `binary_native` arrived as a plain Uint8Array holding the fixture's bytes. */
export function nativeBinaryEvidence(value: unknown, runtime: string): Fields {
  if (!isRecord(value)) {
    throw new TypeError('the native binary payload must be a map');
  }
  const binary = value['binary_native'];
  const text = value['binary_text'];
  const encoded = value['binary_base64'];
  if (!(binary instanceof Uint8Array) || Object.getPrototypeOf(binary) !== Uint8Array.prototype) {
    throw new TypeError(`expected a native Uint8Array, received ${Object.prototype.toString.call(binary)}`);
  }
  if (typeof text !== 'string' || typeof encoded !== 'string') {
    throw new TypeError('expected the binary text and base64 fixtures as strings');
  }
  if (!sameBytes(binary, decodeBase64(encoded))) {
    throw new TypeError('native TypeScript bytes changed across the worker boundary');
  }
  if (sameBytes(binary, new TextEncoder().encode(text))) {
    throw new TypeError('native TypeScript bytes collapsed into the UTF-8 text value');
  }
  return {
    runtime,
    native_type: 'Uint8Array',
    base64: encodeBase64(binary),
    byte_length: binary.length,
    matches_expected: true,
    text_type: 'string',
    text_value: text,
    text_and_bytes_distinct: true,
  };
}
