// Independent, offline v1 proof. No Vuoro code, network or grant handling.
import { createHash, randomUUID } from 'node:crypto';
import {
  closeSync, constants, fstatSync, linkSync, mkdirSync, mkdtempSync, openSync, readSync,
  rmSync, writeFileSync,
} from 'node:fs';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

export const EXPORT_SCHEMA = 'vuoro-task-capsule-export/v1';
export const CHECKPOINT_SCHEMA = 'vuoro-task-capsule/v1';
const LOCAL_SCHEMA = 'agentops-task-capsule-local/v1';
const MAX_REVISION_BYTES = 32 * 1024;
const MAX_TOTAL_BYTES = 64 * 1024;
const MAX_REVISIONS = 16;
const MAX_EXPORT_BYTES = 128 * 1024;
const MAX_LOCAL_BYTES = MAX_EXPORT_BYTES + 1024;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const SHA = /^sha256:[0-9a-f]{64}$/;
const BASE64 = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
const TIMESTAMP = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?Z$/;

export class CapsuleError extends Error {
  constructor(code) { super(code); this.name = 'CapsuleError'; this.code = code; }
}
function requireThat(condition, code) {
  if (!condition) throw new CapsuleError(code);
}
function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}
function exactKeys(value, keys) {
  return isObject(value) && Object.keys(value).length === keys.length &&
    keys.every((key) => Object.hasOwn(value, key));
}
function isUuid(value) { return typeof value === 'string' && value.length === 36 && UUID.test(value); }
function isDigest(value) { return typeof value === 'string' && value.length === 71 && SHA.test(value); }
function digest(bytes) { return `sha256:${createHash('sha256').update(bytes).digest('hex')}`; }
function isTimestamp(value) {
  if (typeof value !== 'string') return false;
  const match = TIMESTAMP.exec(value);
  if (!match || match[0] !== value) return false;
  const [year, month, day, hour, minute, second] = match.slice(1, 7).map(Number);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [0, 31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return year > 0 && month >= 1 && month <= 12 && day >= 1 && day <= days[month] &&
    hour < 24 && minute < 60 && second < 60;
}

// Duplicate member names, non-finite numbers, unsafe integer literals and
// ill-formed strings cannot safely cross parsers. Native JSON.parse alone
// silently accepts duplicate names. Parse only the bounded grammar we need;
// JSON.parse handles each string's escape syntax, never a whole object.
function strictJson(bytes, { maxBytes, maxDepth, maxString, maxEntries, integerOnly = false }) {
  requireThat(bytes instanceof Uint8Array && bytes.length <= maxBytes, 'JSON_BYTE_BOUND');
  let input;
  try { input = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes); }
  catch { throw new CapsuleError('JSON_UTF8'); }
  let offset = 0;
  function whitespace() {
    while (offset < input.length && ' \t\r\n'.includes(input[offset])) offset++;
  }
  function string() {
    requireThat(input[offset] === '"', 'JSON_STRING');
    const start = offset++;
    while (offset < input.length) {
      const char = input[offset++];
      if (char === '\\') { offset++; continue; }
      if (char !== '"') continue;
      let value;
      try { value = JSON.parse(input.slice(start, offset)); }
      catch { throw new CapsuleError('JSON_STRING'); }
      requireThat(value.isWellFormed(), 'JSON_SURROGATE');
      requireThat([...value].length <= maxString, 'JSON_STRING_BOUND');
      return value;
    }
    throw new CapsuleError('JSON_STRING');
  }
  function value(depth) {
    requireThat(depth <= maxDepth, 'JSON_DEPTH');
    whitespace();
    const char = input[offset];
    if (char === '"') return string();
    if (char === '{' || char === '[') {
      const object = char === '{';
      const end = object ? '}' : ']';
      const result = object ? Object.create(null) : [];
      let entries = 0;
      offset++;
      whitespace();
      if (input[offset] === end) { offset++; return result; }
      while (offset < input.length) {
        requireThat(++entries <= maxEntries, 'JSON_ENTRY_BOUND');
        whitespace();
        if (object) {
          const key = string();
          requireThat(!Object.hasOwn(result, key), 'JSON_DUPLICATE_KEY');
          whitespace();
          requireThat(input[offset++] === ':', 'JSON_SYNTAX');
          result[key] = value(depth + 1);
        } else {
          result.push(value(depth + 1));
        }
        whitespace();
        const next = input[offset++];
        if (next === end) return result;
        requireThat(next === ',', 'JSON_SYNTAX');
      }
      throw new CapsuleError('JSON_SYNTAX');
    }
    for (const [literal, parsed] of [['true', true], ['false', false], ['null', null]]) {
      if (input.startsWith(literal, offset)) { offset += literal.length; return parsed; }
    }
    const match = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/.exec(input.slice(offset));
    requireThat(match, 'JSON_SYNTAX');
    offset += match[0].length;
    const parsed = Number(match[0]);
    requireThat(Number.isFinite(parsed), 'JSON_NONFINITE');
    if (integerOnly) requireThat(!/[.eE]/.test(match[0]), 'JSON_INTEGER_REQUIRED');
    if (!/[.eE]/.test(match[0])) requireThat(Number.isSafeInteger(parsed), 'JSON_UNSAFE_INTEGER');
    return parsed;
  }
  const result = value(0);
  whitespace();
  requireThat(offset === input.length, 'JSON_TRAILING_INPUT');
  return result;
}
const EXPORT_LIMIT = { maxBytes: MAX_EXPORT_BYTES, maxDepth: 8, maxString: 64 * 1024, maxEntries: 128, integerOnly: true };
const CHECKPOINT_LIMIT = { maxBytes: MAX_REVISION_BYTES, maxDepth: 12, maxString: 8192, maxEntries: 128 };
const ENTRY_KEYS = [
  'revision', 'parent_revision', 'previous_digest', 'length', 'sha256',
  'accepted_at', 'receipt_id', 'checkpoint_b64',
];

function checkCheckpoint(bytes) {
  const root = strictJson(bytes, CHECKPOINT_LIMIT);
  requireThat(isObject(root) && root.schema === CHECKPOINT_SCHEMA, 'CHECKPOINT_SCHEMA');
  const checks = {
    objective: (x) => typeof x === 'string',
    completion_criteria: (x) => Array.isArray(x) && x.every((v) => typeof v === 'string'),
    checkpoint: isObject,
    sources: (x) => Array.isArray(x) && x.every(isObject),
    pending: Array.isArray,
    findings: Array.isArray,
    producer: isObject,
    assertion_scope: (x) => x === 'client-reported',
  };
  for (const [key, valid] of Object.entries(checks)) {
    if (Object.hasOwn(root, key)) requireThat(valid(root[key]), 'CHECKPOINT_FIELD');
  }
}

function verifyManifest(manifest) {
  requireThat(exactKeys(manifest, [
    'schema', 'checkpoint_schema', 'capsule_id', 'source_incarnation_id', 'head', 'coverage', 'revisions',
  ]), 'EXPORT_FIELDS');
  requireThat(manifest.schema === EXPORT_SCHEMA && manifest.checkpoint_schema === CHECKPOINT_SCHEMA, 'EXPORT_SCHEMA');
  requireThat(isUuid(manifest.capsule_id) && isUuid(manifest.source_incarnation_id), 'EXPORT_ID');
  requireThat(Number.isSafeInteger(manifest.head) && manifest.head >= 0 && manifest.head <= MAX_REVISIONS, 'EXPORT_HEAD');
  const expectedFirst = manifest.head === 0 ? 0 : 1;
  const coverage = manifest.coverage;
  requireThat(exactKeys(coverage, ['first_revision', 'last_revision', 'complete']) &&
    coverage.first_revision === expectedFirst && coverage.last_revision === manifest.head && coverage.complete === true, 'EXPORT_COVERAGE');
  requireThat(Array.isArray(manifest.revisions) && manifest.revisions.length === manifest.head, 'EXPORT_COUNT');
  let previousDigest = null;
  let total = 0;
  const receipts = new Set();
  const entries = [];
  for (const [index, revision] of manifest.revisions.entries()) {
    requireThat(exactKeys(revision, ENTRY_KEYS), 'REVISION_FIELDS');
    requireThat(revision.revision === index + 1 && revision.parent_revision === index &&
      revision.previous_digest === previousDigest, 'REVISION_CHAIN');
    requireThat(isUuid(revision.receipt_id) && !receipts.has(revision.receipt_id) && isTimestamp(revision.accepted_at), 'REVISION_RECEIPT');
    receipts.add(revision.receipt_id);
    requireThat(Number.isSafeInteger(revision.length) && revision.length > 0 &&
      revision.length <= MAX_REVISION_BYTES, 'REVISION_LENGTH');
    total += revision.length;
    requireThat(total <= MAX_TOTAL_BYTES, 'EXPORT_RETAINED_BYTES');
    requireThat(typeof revision.checkpoint_b64 === 'string' && BASE64.test(revision.checkpoint_b64), 'REVISION_ENCODING');
    const checkpoint = Buffer.from(revision.checkpoint_b64, 'base64');
    requireThat(checkpoint.toString('base64') === revision.checkpoint_b64, 'REVISION_ENCODING');
    requireThat(checkpoint.length === revision.length, 'REVISION_LENGTH');
    requireThat(isDigest(revision.sha256) && digest(checkpoint) === revision.sha256, 'REVISION_DIGEST');
    checkCheckpoint(checkpoint);
    previousDigest = revision.sha256;
    // Canonical envelope ordering; the encoded checkpoint bytes never change.
    entries.push(Object.fromEntries(ENTRY_KEYS.map((key) => [key, revision[key]])));
  }
  return {
    manifest: {
      schema: EXPORT_SCHEMA, checkpoint_schema: CHECKPOINT_SCHEMA,
      capsule_id: manifest.capsule_id, source_incarnation_id: manifest.source_incarnation_id,
      head: manifest.head,
      coverage: { first_revision: expectedFirst, last_revision: manifest.head, complete: true },
      revisions: entries,
    },
    summary: { capsule_id: manifest.capsule_id, source_incarnation_id: manifest.source_incarnation_id,
      head: manifest.head, head_digest: previousDigest, retained_bytes: total },
  };
}

export function verifyExport(bytes) { return verifyManifest(strictJson(bytes, EXPORT_LIMIT)); }
function readBounded(file, maxBytes) {
  const fd = openSync(file, constants.O_RDONLY | (constants.O_NONBLOCK ?? 0));
  try {
    const stat = fstatSync(fd);
    requireThat(stat.isFile() && stat.size <= maxBytes, 'FILE_BOUND');
    const buffer = Buffer.alloc(maxBytes + 1);
    let offset = 0;
    while (offset < buffer.length) {
      const got = readSync(fd, buffer, offset, buffer.length - offset, null);
      if (got === 0) break;
      offset += got;
    }
    requireThat(offset <= maxBytes, 'FILE_BOUND');
    return buffer.subarray(0, offset);
  } finally { closeSync(fd); }
}
export function verifyFile(file) { return verifyExport(readBounded(file, MAX_EXPORT_BYTES)); }
function localRecord(directory, id) {
  requireThat(isUuid(id), 'LOCAL_ID');
  const record = strictJson(readBounded(join(directory, `${id}.json`), MAX_LOCAL_BYTES), {
    ...EXPORT_LIMIT, maxBytes: MAX_LOCAL_BYTES, maxDepth: 9,
  });
  requireThat(exactKeys(record, ['schema', 'local_incarnation_id', 'source_export']) &&
    record.schema === LOCAL_SCHEMA && isUuid(record.local_incarnation_id), 'LOCAL_SCHEMA');
  const verified = verifyManifest(record.source_export);
  requireThat(id === verified.summary.capsule_id &&
    record.local_incarnation_id !== verified.summary.source_incarnation_id, 'LOCAL_ID');
  return { ...verified, local_incarnation_id: record.local_incarnation_id };
}

// A fresh local incarnation is a file, not a credential. It contains only
// data. The OS user owns the directory; this is not multi-tenant authorization.
// Install a complete temp record atomically without overwriting an existing one.
export function importLocal(exportBytes, directory) {
  const verified = verifyExport(exportBytes);
  mkdirSync(directory, { recursive: true, mode: 0o700 });
  const id = verified.summary.capsule_id;
  const destination = join(directory, `${id}.json`);
  let incarnation = randomUUID();
  while (incarnation === verified.summary.source_incarnation_id) incarnation = randomUUID();
  const record = { schema: LOCAL_SCHEMA, local_incarnation_id: incarnation, source_export: verified.manifest };
  const temporary = mkdtempSync(join(directory, '.import-'));
  try {
    const candidate = join(temporary, 'record.json');
    writeFileSync(candidate, JSON.stringify(record), { flag: 'wx', mode: 0o600 });
    try { linkSync(candidate, destination); }
    catch (error) {
      if (error.code !== 'EEXIST') throw error;
      const existing = localRecord(directory, id);
      requireThat(JSON.stringify(existing.manifest) === JSON.stringify(verified.manifest), 'LOCAL_DIVERGED_HISTORY');
      return { ...existing.summary, local_incarnation_id: existing.local_incarnation_id, imported: false };
    }
    return { ...verified.summary, local_incarnation_id: incarnation, imported: true };
  } finally { rmSync(temporary, { recursive: true, force: true }); }
}
export function readLocalCheckpoint(directory, id, revision) {
  const local = localRecord(directory, id);
  const selected = revision ?? local.summary.head;
  requireThat(Number.isSafeInteger(selected) && selected > 0 && selected <= local.summary.head, 'LOCAL_REVISION');
  return Buffer.from(local.manifest.revisions[selected - 1].checkpoint_b64, 'base64');
}

function main(argv) {
  const [command, ...args] = argv;
  try {
    if (command === 'verify' && args.length === 1) {
      process.stdout.write(`${JSON.stringify(verifyFile(args[0]).summary)}\n`);
    } else if (command === 'import' && args.length === 2) {
      process.stdout.write(`${JSON.stringify(importLocal(readBounded(args[0], MAX_EXPORT_BYTES), args[1]))}\n`);
    } else if (command === 'read' && (args.length === 2 || args.length === 3)) {
      const revision = args.length === 3 && /^[1-9]\d*$/.test(args[2]) ? Number(args[2]) : args.length === 2 ? undefined : NaN;
      // Explicitly requested output only; no payload logging in verifier/importer.
      process.stdout.write(readLocalCheckpoint(args[0], args[1], revision));
    } else {
      process.stderr.write('usage: node portable-capsule.mjs verify EXPORT | import EXPORT STORE_DIR | read STORE_DIR CAPSULE_UUID [REVISION]\n');
      return 2;
    }
    return 0;
  } catch (error) {
    // Never emit paths, JSON snippets or payload-bearing exceptions on failure.
    process.stderr.write(`${error instanceof CapsuleError ? error.code : 'LOCAL_IO_OR_INTERNAL'}\n`);
    return 1;
  }
}
if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  process.exitCode = main(process.argv.slice(2));
}
