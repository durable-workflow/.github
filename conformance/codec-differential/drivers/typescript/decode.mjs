// Runs the TypeScript SDK's Avro Value decoder over a corpus of payload blobs
// and prints each outcome in the codec differential harness format.
import { readFileSync } from 'node:fs';
import { CodecError, decodePayload } from '@durable-workflow/sdk';

function hex(bytes) {
  return Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength).toString('hex');
}

function canonical(value) {
  if (value === null) {
    return { null: null };
  }
  if (typeof value === 'boolean') {
    return { boolean: value };
  }
  if (typeof value === 'bigint') {
    return { long: value.toString() };
  }
  if (typeof value === 'number') {
    const view = new DataView(new ArrayBuffer(8));
    view.setFloat64(0, value);
    return { double: hex(new Uint8Array(view.buffer)) };
  }
  if (value instanceof Uint8Array) {
    return { bytes: hex(value) };
  }
  if (typeof value === 'string') {
    return { string: value };
  }
  if (Array.isArray(value)) {
    return { array: value.map(canonical) };
  }
  if (typeof value === 'object') {
    return { map: Object.keys(value).map((key) => [key, canonical(value[key])]) };
  }
  throw new TypeError(`unexpected decoded value ${typeof value}`);
}

if (process.argv.length !== 3) {
  process.stderr.write('usage: decode.mjs CORPUS.json\n');
  process.exit(2);
}

const corpus = JSON.parse(readFileSync(process.argv[2], 'utf8'));
const results = corpus.cases.map(({ id, blob }) => {
  try {
    return { id, accepted: true, value: canonical(decodePayload(blob, { longs: 'bigint' })) };
  } catch (error) {
    const code = error instanceof CodecError ? error.code : 'untyped_error';
    return { id, accepted: false, code, message: `${error?.name}: ${error?.message}` };
  }
});
process.stdout.write(`${JSON.stringify({ sdk: 'typescript', results })}\n`);
