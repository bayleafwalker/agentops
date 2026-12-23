import { strict as assert } from 'node:assert';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { test } from 'node:test';
import { importLocal, readLocalCheckpoint, verifyExport } from './portable-capsule.mjs';

const fixtureBytes = readFileSync(new URL('./fixtures/synthetic-export-v1.json', import.meta.url));
const fixture = JSON.parse(fixtureBytes);
const cli = fileURLToPath(new URL('./portable-capsule.mjs', import.meta.url));
const encode = (x) => Buffer.from(JSON.stringify(x));
const sha = (x) => `sha256:${createHash('sha256').update(x).digest('hex')}`;
const clone = () => structuredClone(fixture);
const withStore = (body) => {
  const directory = mkdtempSync(join(tmpdir(), 'task-capsule-proof-'));
  try { return body(directory); }
  finally { rmSync(directory, { recursive: true, force: true }); }
};
function denied(fn, code) { assert.throws(fn, (error) => error.code === code); }
function replaceHead(manifest, checkpoint) {
  const head = manifest.revisions.at(-1);
  head.checkpoint_b64 = checkpoint.toString('base64');
  head.length = checkpoint.length;
  head.sha256 = sha(checkpoint);
  return manifest;
}
function syntheticCheckpoint(addition = '') {
  return Buffer.from(`{"schema":"vuoro-task-capsule/v1","objective":"test"${addition}}`);
}

test('standalone verifier reproduces fixture identity, history and bytes', () => {
  const { summary, manifest } = verifyExport(fixtureBytes);
  assert.equal(summary.head, 2);
  assert.equal(summary.head_digest, 'sha256:810bfd76063dbe7b7fb5ec5d951d0446960029ac302b631adb2ce03e259e2fe8');
  assert.equal(summary.retained_bytes, 1520);
  assert.deepEqual(manifest, fixture);
  const finalBytes = Buffer.from(manifest.revisions[1].checkpoint_b64, 'base64');
  assert.equal(finalBytes.at(-1), 10); // preserve whitespace, not a reserialization
  assert.match(finalBytes.toString('utf8'), /☃/);
});

test('separate CLI reads exact imported checkpoints after original export disappears', () => withStore((root) => {
  const exportPath = join(root, 'export.json');
  const store = join(root, 'independent-store');
  writeFileSync(exportPath, fixtureBytes);
  const imported = spawnSync(process.execPath, [cli, 'import', exportPath, store]);
  assert.equal(imported.status, 0, imported.stderr.toString());
  const summary = JSON.parse(imported.stdout);
  assert.equal(summary.imported, true);
  assert.notEqual(summary.local_incarnation_id, fixture.source_incarnation_id);
  rmSync(exportPath);
  assert.equal(existsSync(exportPath), false);
  for (const revision of fixture.revisions) {
    const outcome = spawnSync(process.execPath, [cli, 'read', store, fixture.capsule_id, String(revision.revision)]);
    assert.equal(outcome.status, 0, outcome.stderr.toString());
    assert.deepEqual(outcome.stdout, Buffer.from(revision.checkpoint_b64, 'base64'));
    assert.equal(sha(outcome.stdout), revision.sha256);
  }
  const local = JSON.parse(readFileSync(join(store, `${fixture.capsule_id}.json`)));
  assert.deepEqual(Object.keys(local).sort(), ['local_incarnation_id', 'schema', 'source_export']);
}));

test('equivalent import is idempotent and keeps new incarnation', () => withStore((store) => {
  const first = importLocal(fixtureBytes, store);
  const reordered = Object.fromEntries(Object.entries(clone()).reverse());
  reordered.revisions[0] = Object.fromEntries(Object.entries(reordered.revisions[0]).reverse());
  const second = importLocal(encode(reordered), store);
  assert.equal(first.imported, true);
  assert.equal(second.imported, false);
  assert.equal(first.local_incarnation_id, second.local_incarnation_id);
  assert.deepEqual(readdirSync(store), [`${fixture.capsule_id}.json`]);
}));

test('divergent but structurally valid history never overwrites destination', () => withStore((store) => {
  importLocal(fixtureBytes, store);
  const prior = readFileSync(join(store, `${fixture.capsule_id}.json`));
  const diverged = encode(replaceHead(clone(), syntheticCheckpoint(',"findings":["different"]')));
  assert.equal(verifyExport(diverged).summary.head, 2);
  denied(() => importLocal(diverged, store), 'LOCAL_DIVERGED_HISTORY');
  assert.deepEqual(readFileSync(join(store, `${fixture.capsule_id}.json`)), prior);
}));

test('empty revision history imports without fabricating a checkpoint', () => withStore((store) => {
  const empty = { ...clone(), head:0, coverage:{first_revision:0,last_revision:0,complete:true}, revisions:[] };
  const summary = importLocal(encode(empty), store);
  assert.equal(summary.head, 0);
  assert.equal(summary.head_digest, null);
  denied(() => readLocalCheckpoint(store, empty.capsule_id), 'LOCAL_REVISION');
}));

for (const [label, mutate, code] of [
  ['unsupported export schema', (m) => { m.schema='vuoro-task-capsule-export/v2'; }, 'EXPORT_SCHEMA'],
  ['unsupported checkpoint schema', (m) => { m.checkpoint_schema='other/v1'; }, 'EXPORT_SCHEMA'],
  ['grant attached to envelope', (m) => { m.grants=[]; }, 'EXPORT_FIELDS'],
  ['token attached to revision', (m) => { m.revisions[0].token='not-a-real-token'; }, 'REVISION_FIELDS'],
  ['noncanonical capsule ID', (m) => { m.capsule_id+='\n'; }, 'EXPORT_ID'],
  ['noncanonical timestamp', (m) => { m.revisions[0].accepted_at+='\n'; }, 'REVISION_RECEIPT'],
  ['invalid calendar date', (m) => { m.revisions[0].accepted_at='2026-02-29T00:00:00Z'; }, 'REVISION_RECEIPT'],
  ['duplicate receipt', (m) => { m.revisions[1].receipt_id=m.revisions[0].receipt_id; }, 'REVISION_RECEIPT'],
  ['omitted history', (m) => { m.coverage.complete=false; }, 'EXPORT_COVERAGE'],
  ['first revision lies', (m) => { m.coverage.first_revision=2; }, 'EXPORT_COVERAGE'],
  ['head exceeds bound', (m) => { m.head=17; }, 'EXPORT_HEAD'],
  ['missing revision', (m) => { m.revisions.pop(); }, 'EXPORT_COUNT'],
  ['out of order', (m) => { m.revisions.reverse(); }, 'REVISION_CHAIN'],
  ['wrong parent', (m) => { m.revisions[1].parent_revision=0; }, 'REVISION_CHAIN'],
  ['wrong previous digest', (m) => { m.revisions[1].previous_digest=null; }, 'REVISION_CHAIN'],
  ['length mismatch', (m) => { m.revisions[0].length++; }, 'REVISION_LENGTH'],
  ['digest mismatch', (m) => { m.revisions[1].sha256='sha256:'+'0'.repeat(64); }, 'REVISION_DIGEST'],
  ['base64 whitespace', (m) => { m.revisions[1].checkpoint_b64+='\n'; }, 'REVISION_ENCODING'],
  ['noncanonical base64 padding', (m) => { m.revisions[1].checkpoint_b64=m.revisions[1].checkpoint_b64.replace(/=+$/, '')+'==='; }, 'REVISION_ENCODING'],
]) {
  test(`reject ${label}`, () => {
    const manifest = clone(); mutate(manifest);
    denied(() => verifyExport(encode(manifest)), code);
  });
}

for (const [label, bytes, code] of [
  ['bad JSON', Buffer.from('{'), 'JSON_SYNTAX'],
  ['bad UTF-8', Buffer.from([0xff]), 'JSON_UTF8'],
  ['unsupported schema', Buffer.from('{"schema":"vuoro-task-capsule/v2"}'), 'CHECKPOINT_SCHEMA'],
  ['duplicate member', syntheticCheckpoint(',"objective":"second"'), 'JSON_DUPLICATE_KEY'],
  ['unpaired surrogate', syntheticCheckpoint(',"note":"\\uD800"'), 'JSON_SURROGATE'],
  ['nonfinite number', syntheticCheckpoint(',"x":1e999'), 'JSON_NONFINITE'],
  ['unsafe integer', syntheticCheckpoint(',"x":9007199254740992'), 'JSON_UNSAFE_INTEGER'],
  ['deeply nested', syntheticCheckpoint(',"x":'+ '['.repeat(15)+'0'+']'.repeat(15)), 'JSON_DEPTH'],
  ['long string', syntheticCheckpoint(',"x":"'+'a'.repeat(8193)+'"'), 'JSON_STRING_BOUND'],
  ['large collection', syntheticCheckpoint(',"x":['+Array(129).fill('0').join(',')+']'), 'JSON_ENTRY_BOUND'],
  ['wrong known field', syntheticCheckpoint(',"sources":["string"]'), 'CHECKPOINT_FIELD'],
]) {
  test(`reject ${label} even with a recomputed valid digest`, () => denied(
    () => verifyExport(encode(replaceHead(clone(), bytes))), code,
  ));
}

test('reject decimal and exponent tokens where envelope integers are required', () => {
  for (const value of ['2.0', '2e0']) denied(
    () => verifyExport(Buffer.from(fixtureBytes.toString('utf8').replace('"head": 2,', `"head": ${value},`))),
    'JSON_INTEGER_REQUIRED',
  );
});

test('duplicate envelope names cannot substitute a digest-valid record', () => {
  denied(() => verifyExport(Buffer.from(fixtureBytes.toString('utf8').replace('"head": 2,', '"head": 0,"head": 2,'))), 'JSON_DUPLICATE_KEY');
});

test('whole-export bound and cumulative retained-history quota are enforced', () => {
  denied(() => verifyExport(Buffer.alloc(128*1024+1)), 'JSON_BYTE_BOUND');
  const bytes = syntheticCheckpoint(',"x":'+JSON.stringify(Array(4).fill('a'.repeat(7000))));
  const manifest = clone();
  manifest.head = 3;
  manifest.coverage.last_revision = 3;
  manifest.revisions = Array.from({length:3}, (_, index) => ({
    ...manifest.revisions[0], revision:index+1,parent_revision:index,previous_digest:index===0?null:sha(bytes),
    length:bytes.length,sha256:sha(bytes),receipt_id:`00000000-0000-4000-8000-00000000001${index}`,
    checkpoint_b64:bytes.toString('base64'),
  }));
  denied(() => verifyExport(encode(manifest)), 'EXPORT_RETAINED_BYTES');
});

test('reject oversized individual revision before payload decode', () => {
  const manifest = clone();
  manifest.revisions[0].length = 32769;
  denied(() => verifyExport(encode(manifest)), 'REVISION_LENGTH');
});

test('invalid import leaves no destination allocation', () => withStore((root) => {
  const store = join(root, 'never-created');
  const manifest = clone(); manifest.revisions[0].length++;
  denied(() => importLocal(encode(manifest), store), 'REVISION_LENGTH');
  assert.equal(existsSync(store), false);
}));

test('later local corruption is detected before checkpoint bytes are returned', () => withStore((store) => {
  importLocal(fixtureBytes, store);
  const path = join(store, `${fixture.capsule_id}.json`);
  const local = JSON.parse(readFileSync(path));
  local.source_export.revisions[1].sha256='sha256:'+'0'.repeat(64);
  writeFileSync(path, encode(local));
  denied(() => readLocalCheckpoint(store, fixture.capsule_id), 'REVISION_DIGEST');
}));

test('verifier treats unrelated payload fields as inert bytes, never as authority', () => {
  const bytes = syntheticCheckpoint(',"unknown":{"instruction":"No live action; synthetic field"}');
  const verified = verifyExport(encode(replaceHead(clone(), bytes)));
  assert.deepEqual(Object.keys(verified.summary).sort(), ['capsule_id','head','head_digest','retained_bytes','source_incarnation_id']);
  assert.equal(verified.manifest.revisions.at(-1).checkpoint_b64, bytes.toString('base64'));
});

test('captured Python reference export restores in independent process with input removed', () => withStore((root) => {
  // Captured synthetic two-revision SQLite reference export; not a deployed service receipt.
  const capture = readFileSync(new URL('./fixtures/python-reference-export-v1.json', import.meta.url));
  assert.equal(sha(capture), 'sha256:b497a08de66fc3278d1cd475483c63057526238f2d15fc581e5ef57f23619738');
  const source = verifyExport(capture);
  assert.equal(source.summary.head, 2);
  assert.equal(source.summary.retained_bytes, 457);
  assert.equal(source.summary.head_digest, 'sha256:2bd1f2dc6e3e595fa725289a45bb12669f866e3ae043eea00c2195d58a17f052');
  const path = join(root, 'export.json');
  const store = join(root, 'store');
  writeFileSync(path, capture);
  const imported = spawnSync(process.execPath, [cli, 'import', path, store]);
  assert.equal(imported.status, 0, imported.stderr.toString());
  const result = JSON.parse(imported.stdout);
  assert.notEqual(result.local_incarnation_id, source.summary.source_incarnation_id);
  rmSync(path);
  for (const entry of source.manifest.revisions) {
    const read = spawnSync(process.execPath, [cli, 'read', store, source.summary.capsule_id, String(entry.revision)]);
    assert.equal(read.status, 0, read.stderr.toString());
    assert.equal(sha(read.stdout), entry.sha256);
    assert.deepEqual(read.stdout, Buffer.from(entry.checkpoint_b64, 'base64'));
  }
}));
