import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {mkdir, readFile, readdir, writeFile} from 'node:fs/promises';
import {join} from 'node:path';

const sha256 = bytes => createHash('sha256').update(bytes).digest('hex');
const pick = (value, keys) => Object.fromEntries(keys.filter(k => value?.[k] !== undefined).map(k => [k, value[k]]));

// Only aggregate receipt fields; never copy state.json, budget.json or API input.
export function safeReceipt(row) {
  if (!row) return null;
  const result = pick(row, ['day', 'used', 'originCalls', 'coverage', 'run', 'outcome',
    'event', 'statusConflicts', 'statusRegressions']);
  result.comparison = pick(row.comparison, ['ok', 'reason', 'coverage', 'groups', 'changes',
    'chargers', 'rows', 'unique', 'duplicates', 'diagnosticsUnavailable']);
  for (const key of ['conflicts', 'mismatches']) {
    if (row.comparison?.[key]) result.comparison[key] = Object.fromEntries(
      Object.entries(row.comparison[key]).filter(([, v]) => typeof v === 'number' && Number.isFinite(v)));
  }
  return result;
}

export async function makeAudit({root = '.pages', receipt = null, env = process.env,
  now = () => new Date().toISOString()} = {}) {
  const files = [];
  async function visit(relative = '') {
    for (const entry of (await readdir(join(root, relative), {withFileTypes: true})).sort((a,b) => a.name.localeCompare(b.name))) {
      const path = relative ? relative + '/' + entry.name : entry.name;
      if (entry.isDirectory()) await visit(path);
      else {
        assert(entry.isFile() && !entry.isSymbolicLink(), 'Non-regular publication file');
        const bytes = await readFile(join(root, path));
        files.push({path, bytes: bytes.length, sha256: sha256(bytes)});
      }
    }
  }
  await visit();
  const manifestBytes = await readFile(join(root, 'data/manifest.json'));
  const buildBytes = await readFile(join(root, 'build-info.json'));
  const manifest = JSON.parse(manifestBytes), build = JSON.parse(buildBytes);
  assert.equal(build.sourceRevision, env.GITHUB_SHA, 'Build/source revision mismatch');
  assert.equal(build.generatedAt, manifest.generatedAt, 'Build/manifest generation mismatch');
  const artifactId = Number(env.PAGES_ARTIFACT_ID);
  assert(Number.isSafeInteger(artifactId) && artifactId > 0, 'Missing Pages artifact ID');
  if (receipt) {
    assert.equal(receipt.run, env.GITHUB_RUN_ID, 'Receipt run mismatch');
    assert.equal(receipt.coverage, manifest.statusCoverageAt, 'Receipt coverage mismatch');
  }
  const audit = {
    schemaVersion: 1, repository: env.GITHUB_REPOSITORY, runId: env.GITHUB_RUN_ID,
    runAttempt: Number(env.GITHUB_RUN_ATTEMPT), sourceRevision: env.GITHUB_SHA,
    pagesArtifactId: artifactId, createdAt: now(),
    publication: env.PUBLICATION, verification: env.VERIFICATION,
    receiptConfirmed: env.RECEIPT_CONFIRMED,
    generatedAt: manifest.generatedAt, coverage: manifest.statusCoverageAt,
    manifestSha256: sha256(manifestBytes), buildInfoSha256: sha256(buildBytes),
    fileCount: files.length, uncompressedBytes: files.reduce((n, x) => n + x.bytes, 0),
    checksumsSha256: sha256(Buffer.from(JSON.stringify(files))),
    // This records the existing check's scope, not a claim that every public byte was fetched.
    publicCheck: 'verify-pages.mjs: manifest before/after; attempt, fees, first region, search, shards 00/ff; CORS',
    localCheck: 'build-pages.mjs: full inventory and 256 registries',
    receipt: safeReceipt(receipt)
  };
  return {audit, files, manifestBytes, buildBytes};
}

if (import.meta.main) {
  let receipt = null;
  try { receipt = JSON.parse(await readFile('.cache/ev-candidate.json', 'utf8')); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  const env = {...process.env, GITHUB_REPOSITORY: process.env.SOURCE_REPOSITORY,
    GITHUB_SHA: process.env.SOURCE_SHA, GITHUB_RUN_ID: process.env.SOURCE_RUN_ID,
    GITHUB_RUN_ATTEMPT: process.env.SOURCE_RUN_ATTEMPT};
  const {audit, files, manifestBytes, buildBytes} = await makeAudit({receipt, env});
  await mkdir('publication-audit', {recursive: true});
  const outputs = {'audit.json': JSON.stringify(audit), 'checksums.json': JSON.stringify(files),
    'manifest.json': manifestBytes, 'build-info.json': buildBytes};
  let size = 0;
  for (const [name, content] of Object.entries(outputs)) {
    size += Buffer.byteLength(content);
    assert(size <= 2 * 1024 * 1024, 'Audit exceeds 2 MiB bound; preserve full artifact');
    await writeFile('publication-audit/' + name, content);
  }
  console.log(JSON.stringify({run: audit.runId, files: audit.fileCount, auditBytes: size,
    verification: audit.verification, comparison: audit.receipt?.comparison?.ok ?? null}));
}
