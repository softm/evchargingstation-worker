import {test} from 'node:test';
import assert from 'node:assert/strict';
import {cleanupPlan, cleanup, verifyAuditFiles, prepare} from '../scripts/pages-artifact-cleanup.mjs';
import {makeAudit, safeReceipt} from '../scripts/publication-audit.mjs';
import {mkdtemp, mkdir, writeFile, rm, symlink} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';

const repository = 'softm/evchargingstation-worker';
const stamp = '2026-12-31T01:00:00Z', sha = 'a'.repeat(40);
function fixture() {
  const run = {id: 100, run_attempt: 1, head_sha: sha, head_branch: 'main',
    repository: {full_name: repository}, head_repository: {full_name: repository},
    path: '.github/workflows/collect-and-deploy.yml', status: 'completed', conclusion: 'success'};
  const artifact = (id, name) => ({id, name, size_in_bytes: 77000000, expired: false,
    expires_at: '2027-01-01T01:00:00Z', workflow_run: {id: 100, head_sha: sha, head_branch: 'main'}});
  const evidence = {...artifact(12, 'ev-audit-100-1'), size_in_bytes: 35000, expires_at: '2027-01-07T01:00:00Z', workflow_run: {id:200,head_sha:sha,head_branch:'main'}};
  return {run, runId: 100, attempt: 1, now: Date.parse(stamp), auditArtifacts: [evidence], auditRunId:200, auditSha:sha,
    jobs: ['build','deploy'].map(name => ({name, status: 'completed', conclusion: 'success', steps:['Deploy Pages','Verify published Pages bytes','Confirm the ledger only after verifying published files'].map(name=>({name,conclusion:'success'}))})),
    artifacts: [artifact(11, 'ev-data-1'), artifact(13, 'minute-day'), artifact(14, 'station-map-100-1'),
      artifact(15, 'minute-corrections-s0'), artifact(16, 'ev-receipt-1')],
    audit: {schemaVersion: 1, repository, runId: '100', runAttempt: 1, sourceRevision: sha,
      pagesArtifactId: 11, publication: 'success', verification: 'success', receiptConfirmed: 'success',
      manifestSha256: 'b'.repeat(64), buildInfoSha256: 'c'.repeat(64), checksumsSha256: 'd'.repeat(64),
      fileCount: 300, uncompressedBytes: 90000000, coverage: stamp,
      receipt: {run: '100', outcome: 'success', originCalls: 2, coverage: stamp,
        comparison: {ok: true, coverage: stamp}}}};
}
test('only the exact completed Pages artifact is eligible; audit and experiment artifacts survive', () => {
  const p = cleanupPlan(fixture());
  assert.equal(p.eligible, true); assert.equal(p.artifactId, 11); assert.equal(p.auditArtifactId, 12);
});

const cases = {
  'failed deployment': f => f.run.conclusion = 'failure',
  'cancelled run': f => f.run.conclusion = 'cancelled',
  'active run': f => f.run.status = 'in_progress',
  'fork': f => f.run.head_repository.full_name = 'someone/evchargingstation-worker',
  'wrong workflow': f => f.run.path = '.github/workflows/minute-day.yml',
  'wrong branch': f => f.run.head_branch = 'feature',
  'new attempt': f => f.run.run_attempt = 2,
  'rerun event': f => { f.run.run_attempt = 2; f.attempt = 2; },
  'missing verification': f => f.audit.verification = 'skipped',
  'stale public manifest': f => f.audit.verification = 'failure',
  'receipt cache failure': f => f.jobs[1].conclusion = 'failure',
  'audit upload failure': f => f.auditArtifacts = [],
  'absent deploy job': f => f.jobs.pop(),
  'verification step failed': f => f.jobs[1].steps[1].conclusion = 'failure',
  'missing receipt': f => f.audit.receipt = null,
  'unconfirmed receipt': f => f.audit.receiptConfirmed = 'skipped',
  'missing origin calls': f => delete f.audit.receipt.originCalls,
  'non-numeric origin calls': f => f.audit.receipt.originCalls = '2',
  'zero calls / skip mode': f => f.audit.receipt.originCalls = 0,
  'STATUS_CONFLICT despite deploy success': f => f.audit.receipt.comparison = {ok: false, reason: 'STATUS_CONFLICT', chargers: 2},
  'conflict counter': f => f.audit.receipt.statusConflicts = 1,
  'regression counter': f => f.audit.receipt.statusRegressions = 1,
  'different comparison coverage': f => f.audit.receipt.comparison.coverage = '2026-12-30T01:00:00Z',
  'wrong source commit': f => f.audit.sourceRevision = 'e'.repeat(40),
  'wrong receipt run': f => f.audit.receipt.run = '101',
  'wrong artifact ID': f => f.audit.pagesArtifactId = 13,
  'another run artifact': f => f.artifacts[0].workflow_run.id = 101,
  'expired pages': f => f.artifacts[0].expired = true,
  'missing audit artifact': f => f.auditArtifacts = [],
  'duplicate pages name': f => f.artifacts.push({...f.artifacts[0], id: 17}),
  'expired audit': f => f.auditArtifacts[0].expires_at = stamp,
  'short audit retention': f => f.auditArtifacts[0].expires_at = '2027-01-02T01:00:00Z',
  'empty audit': f => f.auditArtifacts[0].size_in_bytes = 0,
  'oversized audit': f => f.auditArtifacts[0].size_in_bytes = 3 * 1024 * 1024,
  'missing checksum': f => delete f.audit.checksumsSha256
  ,'audit from another maintenance run': f => f.auditArtifacts[0].workflow_run.id = 201
  ,'audit from another code revision': f => f.auditArtifacts[0].workflow_run.head_sha = 'e'.repeat(40)
};
for (const [name, change] of Object.entries(cases)) test('preserve: ' + name, () => {
  const f = fixture(); change(f); assert.equal(cleanupPlan(f).eligible, false);
});

function mocked(f, {beforeRead, deleteStatus} = {}) {
  let reads = 0; const deleted = [], messages = [];
  return {deleted, messages, context: {eventName: 'workflow_run', workflow:'Inspect completed EV Pages artifacts', runId:200, sha, repo: {owner:'softm', repo:'evchargingstation-worker'},
    payload: {action:'completed', workflow_run: {id:100,run_attempt:1}}},
    github: {rest: {actions: {
      getWorkflowRun: async () => { beforeRead?.(++reads, f); return {data:f.run}; },
      listWorkflowRunArtifacts: 'artifacts',
      deleteArtifact: async args => { deleted.push(args.artifact_id); if(deleteStatus) throw Object.assign(new Error('delete failed'), {status:deleteStatus}); }
    }}, paginate: async (route,args) => route === 'artifacts' ? (args.run_id===200?f.auditArtifacts:f.artifacts) : f.jobs},
    core: {info: x=>messages.push(x), setOutput: ()=>{}, summary: {addRaw(){return this;}, async write(){}}}};
}
test('default dry-run makes zero DELETE calls', async () => {
  const f = fixture(), client = mocked(f);
  await cleanup({...client, audit:f.audit, now:()=>f.now});
  assert.deepEqual(client.deleted, []); assert.match(client.messages[0], /dry-run/);
});
test('explicit apply rechecks and deletes only the bound Pages ID', async () => {
  const f = fixture(), client = mocked(f);
  await cleanup({...client, audit:f.audit, now:()=>f.now, apply:true});
  assert.deepEqual(client.deleted, [11]);
});
test('rerun starting between plan and apply preserves every artifact', async () => {
  const f = fixture(), client = mocked(f, {beforeRead:(n,f)=>{if(n===2)f.run.run_attempt=2;}});
  await assert.rejects(cleanup({...client, audit:f.audit, now:()=>f.now, apply:true}), /changed/);
  assert.deepEqual(client.deleted, []);
});
test('already absent artifact is idempotent; permission and rate failures surface', async () => {
  for (const status of [404,403,429,500]) {
    const f=fixture(), client=mocked(f,{deleteStatus:status});
    const action=cleanup({...client,audit:f.audit,now:()=>f.now,apply:true});
    if(status===404)await action;else await assert.rejects(action,/delete failed/);
  }
});
test('wrong event context cannot invoke cleanup', async () => {
  const f=fixture(), client=mocked(f);client.context.eventName='push';
  await assert.rejects(cleanup({...client,audit:f.audit,apply:true}),/Unexpected/);
  assert.deepEqual(client.deleted,[]);
});
test('audit stores exact public checksums, detects tampering, rejects revision drift and symlinks', async () => {
  const root=await mkdtemp(join(tmpdir(),'ev-audit-'));
  try {
    await mkdir(join(root,'data'));
    const manifest={generatedAt:stamp,statusCoverageAt:stamp};
    await writeFile(join(root,'data/manifest.json'),JSON.stringify(manifest));
    await writeFile(join(root,'build-info.json'),JSON.stringify({sourceRevision:sha,generatedAt:stamp}));
    const env={GITHUB_SHA:sha,GITHUB_REPOSITORY:repository,GITHUB_RUN_ID:'100',GITHUB_RUN_ATTEMPT:'1',PAGES_ARTIFACT_ID:'11',
      PUBLICATION:'success',VERIFICATION:'success',RECEIPT_CONFIRMED:'success'};
    const result=await makeAudit({root,env,receipt:fixture().audit.receipt});
    const files={'manifest.json':result.manifestBytes,'build-info.json':result.buildBytes,'checksums.json':Buffer.from(JSON.stringify(result.files))};
    verifyAuditFiles(result.audit,files);
    assert.throws(()=>verifyAuditFiles(result.audit,{...files,'manifest.json':Buffer.from('{}')}),/checksum mismatch/);
    await assert.rejects(makeAudit({root,env:{...env,GITHUB_SHA:'f'.repeat(40)}}),/revision mismatch/);
    await symlink(join(root,'build-info.json'),join(root,'linked'));
    await assert.rejects(makeAudit({root,env}),/Non-regular/);
  } finally {await rm(root,{recursive:true,force:true});}
});
test('audit receipt excludes private input and credential fields', () => {
  const safe=safeReceipt({...fixture().audit.receipt,serviceKey:'private',input:[['raw']],
    comparison:{ok:false,reason:'STATUS_CONFLICT',body:'private',conflicts:{count:2,raw:'private'}}});
  assert(!JSON.stringify(safe).includes('private'));
  assert.deepEqual(safe.comparison.conflicts,{count:2});
});

test('read-only preparation discovers exact source IDs and actual source step outcomes', async () => {
  const f=fixture(), client=mocked(f), outputs={};
  client.core.setOutput=(k,v)=>outputs[k]=v;
  await prepare(client);
  assert.equal(outputs.pages_id,'11'); assert.equal(outputs.receipt_id,'16');
  assert.equal(outputs.verification,'success'); assert.deepEqual(client.deleted,[]);
});
test('missing Pages artifact prepares no deletion or fallback to another artifact', async () => {
  const f=fixture();f.artifacts=f.artifacts.filter(a=>a.id!==11);
  const client=mocked(f), outputs={};client.core.setOutput=(k,v)=>outputs[k]=v;
  await prepare(client);assert.deepEqual(outputs,{});assert.deepEqual(client.deleted,[]);
});
test('preparation rejects changed attempts, foreign repository and incomplete source', async () => {
  for(const change of [f=>f.run.run_attempt=2,f=>f.run.head_repository.full_name='other/repo',f=>f.run.status='in_progress']) {
    const f=fixture();change(f);const client=mocked(f);
    await assert.rejects(prepare(client),/not trusted/);assert.deepEqual(client.deleted,[]);
  }
});

for (const [label, change] of Object.entries({
  'failed source': f => f.run.conclusion = 'failure',
  'failed verification': f => f.jobs[1].steps[1].conclusion = 'failure',
  'rerun': f => {f.run.run_attempt = 2; f.attempt = 2;}
})) test('preparation retains without downloading: ' + label, async () => {
  const f=fixture(); change(f); const client=mocked(f), outputs={};
  client.context.payload.workflow_run.run_attempt=f.run.run_attempt;
  client.core.setOutput=(k,v)=>outputs[k]=v;
  await prepare(client); assert.deepEqual(outputs,{}); assert.deepEqual(client.deleted,[]);
});

for (const [label, change] of Object.entries(cases)) test('apply cannot delete: ' + label, async () => {
  const f=fixture(); change(f); const client=mocked(f);
  await cleanup({...client,audit:f.audit,now:()=>f.now,apply:true});
  assert.deepEqual(client.deleted,[]);
});

for (const eventName of ['schedule', 'workflow_dispatch', 'push']) {
  test('trusted main catch-up validates and deletes only the selected source: '+eventName, async () => {
    const f=fixture(), client=mocked(f);
    Object.assign(client.context,{eventName,ref:'refs/heads/main',payload:{}});
    await cleanup({...client,sourceRunId:'100',audit:f.audit,now:()=>f.now,apply:true});
    assert.deepEqual(client.deleted,[11]);
  });
  test('catch-up rejects other branches: '+eventName, async () => {
    const f=fixture(),client=mocked(f);
    Object.assign(client.context,{eventName,ref:'refs/heads/untrusted',payload:{}});
    await assert.rejects(cleanup({...client,sourceRunId:'100',audit:f.audit,apply:true}),/Unexpected/);
    assert.deepEqual(client.deleted,[]);
  });
}

test('catch-up workflow selection uses supported artifact route and skips existing audits', async () => {
  const {readFileSync}=await import('node:fs');
  const source=readFileSync(new URL('../.github/workflows/pages-artifact-cleanup.yml',import.meta.url),'utf8');
  const code=source.split('script: |')[1].split('\n  plan:')[0].split('\n').map(x=>x.replace(/^ {12}/,'')).join('\n');
  const outputs={};
  const github={rest:{actions:{
    listWorkflowRuns:async()=>({data:{workflow_runs:[{id:1,run_attempt:1},{id:2,run_attempt:1},{id:3,run_attempt:2}]}}),
    listWorkflowRunArtifacts:'run-artifacts'
  }},request:async(route,args)=>{
    assert.equal(route,'GET /repos/{owner}/{repo}/actions/artifacts');
    return {data:{artifacts:args.name==='ev-audit-1-1'?[{expired:false}]:[]}};
  },paginate:async()=>[{name:'ev-data-1',expired:false},{name:'ev-receipt-1',expired:false}]};
  await new (Object.getPrototypeOf(async function(){}).constructor)('github','context','core',code)(github,{eventName:'schedule',repo:{owner:'softm',repo:'evchargingstation-worker'}},{setOutput:(k,v)=>outputs[k]=v});
  assert.equal(outputs.runs,'[2]');
});
