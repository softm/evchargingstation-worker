import {readFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';

const REPOSITORY = 'softm/evchargingstation-worker';
const WORKFLOW = '.github/workflows/collect-and-deploy.yml';
const MAINTENANCE = 'Inspect completed EV Pages artifacts';
function sourceEvent(context, sourceRunId) {
  if (context.eventName === 'workflow_run' && context.payload.action === 'completed') return context.payload.workflow_run;
  if (['schedule', 'workflow_dispatch', 'push'].includes(context.eventName) && context.ref === 'refs/heads/main' &&
      /^\d+$/.test(String(sourceRunId || ''))) return {id:Number(sourceRunId)};
  throw new Error('Unexpected cleanup context');
}
const stepOutcome = (jobs, name) => jobs.find(j => j.name === 'deploy')?.steps?.find(s => s.name === name)?.conclusion || 'skipped';

// Return no candidate on any missing, stale or ambiguous evidence.
export function cleanupPlan({run, jobs, artifacts, auditArtifacts, auditRunId, auditSha, audit, runId, attempt, now = Date.now()}) {
  const keep = reason => ({eligible: false, reason});
  if (run.repository?.full_name !== REPOSITORY || run.head_repository?.full_name !== REPOSITORY ||
      run.head_branch !== 'main' || run.path !== WORKFLOW || String(run.id) !== String(runId)) return keep('source');
  if (run.status !== 'completed' || run.conclusion !== 'success') return keep('run-not-successful');
  // Re-runs are diagnostic/recovery work; never remove their artifacts here.
  if (attempt !== 1 || run.run_attempt !== attempt) return keep('rerun-or-stale-event');
  const successful = name => jobs.filter(j => j.name === name && j.status === 'completed' && j.conclusion === 'success').length === 1;
  if (!['build', 'deploy'].every(successful)) return keep('jobs-not-successful');
  if (!['Deploy Pages','Verify published Pages bytes','Confirm the ledger only after verifying published files']
    .every(name => stepOutcome(jobs, name) === 'success')) return keep('source-step-not-successful');
  if (audit?.schemaVersion !== 1 || audit.repository !== REPOSITORY ||
      audit.runId !== String(run.id) || audit.runAttempt !== attempt ||
      audit.sourceRevision !== run.head_sha || !/^[a-f0-9]{40}$/.test(audit.sourceRevision)) return keep('audit-identity');
  if (!['publication','verification','receiptConfirmed'].every(k => audit[k] === 'success')) return keep('verification-or-receipt');
  if (!['manifestSha256','buildInfoSha256','checksumsSha256'].every(k => /^[a-f0-9]{64}$/.test(audit[k] || '')) ||
      !Number.isSafeInteger(audit.fileCount) || audit.fileCount < 256 ||
      !Number.isSafeInteger(audit.uncompressedBytes) || audit.uncompressedBytes <= 0) return keep('audit-incomplete');
  const row = audit.receipt;
  if (!row || row.run !== String(run.id) || row.outcome !== 'success' || !Number.isSafeInteger(row.originCalls) || row.originCalls <= 0 ||
      row.coverage !== audit.coverage || !Number.isFinite(Date.parse(row.coverage)) ||
      row.comparison?.ok !== true || row.comparison.coverage !== row.coverage ||
      (row.statusConflicts ?? 0) !== 0 || (row.statusRegressions ?? 0) !== 0) return keep('comparison-not-clean');
  const pageName = `ev-data-${attempt}`, evidenceName = `ev-audit-${run.id}-${attempt}`;
  const pages = artifacts.filter(a => a.name === pageName);
  const evidence = auditArtifacts.filter(a => a.name === evidenceName);
  if (pages.length !== 1 || evidence.length !== 1) return keep('missing-or-ambiguous-artifacts');
  const page = pages[0], proof = evidence[0];
  for (const [a, expectedRun, expectedSha] of [[page, run.id, run.head_sha], [proof, auditRunId, auditSha]]) {
    if (a.expired || Date.parse(a.expires_at) <= now || !Number.isFinite(Date.parse(a.expires_at)) ||
        a.workflow_run?.id !== expectedRun || a.workflow_run?.head_sha !== expectedSha ||
        a.workflow_run?.head_branch !== 'main' || !Number.isSafeInteger(a.id) || a.id <= 0) return keep('artifact-identity-or-expired');
  }
  if (page.id !== audit.pagesArtifactId || page.size_in_bytes <= 0 || proof.size_in_bytes <= 0 ||
      proof.size_in_bytes > 2 * 1024 * 1024 || Date.parse(proof.expires_at) - now < 6 * 86400000) return keep('evidence-retention-or-size');
  return {eligible: true, artifactId: page.id, auditArtifactId: proof.id, bytes: page.size_in_bytes,
    reason: 'verified-publication-and-preserved-audit'};
}

// Invoked only by the independent completed-run workflow. Tests inject the client.
export async function cleanup({github, context, core, audit, apply = false, now = Date.now, sourceRunId = process.env.SOURCE_RUN_ID}) {
  if (context.workflow !== MAINTENANCE ||
      `${context.repo.owner}/${context.repo.repo}` !== REPOSITORY) throw new Error('Unexpected cleanup context');
  const event = sourceEvent(context, sourceRunId);
  if (!event.run_attempt) event.run_attempt = (await github.rest.actions.getWorkflowRun({...context.repo,run_id:event.id})).data.run_attempt;
  const args = {...context.repo, run_id: event.id};
  async function inspect() {
    const {data: run} = await github.rest.actions.getWorkflowRun(args);
    const jobs = await github.paginate('GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt_number}/jobs',
      {...args, attempt_number: event.run_attempt, per_page: 100});
    const artifacts = await github.paginate(github.rest.actions.listWorkflowRunArtifacts, {...args, per_page: 100});
    const auditArtifacts = await github.paginate(github.rest.actions.listWorkflowRunArtifacts,
      {...context.repo, run_id: context.runId, per_page: 100});
    return cleanupPlan({run, jobs, artifacts, auditArtifacts, auditRunId: context.runId, auditSha: context.sha,
      audit, runId: event.id, attempt: event.run_attempt, now: now()});
  }
  let plan = await inspect();
  core.info(JSON.stringify({...plan, mode: apply ? 'apply' : 'dry-run'}));
  if (apply && plan.eligible) {
    const fresh = await inspect();
    if (!fresh.eligible || fresh.artifactId !== plan.artifactId || fresh.auditArtifactId !== plan.auditArtifactId)
      throw new Error('Cleanup evidence changed; preserved artifact');
    plan = fresh;
    try {
      await github.rest.actions.deleteArtifact({...context.repo, artifact_id: plan.artifactId});
    } catch (error) {
      // Another expiration/cleanup is harmless, but permission/rate errors must remain visible.
      if (error.status !== 404) throw error;
      core.info('Artifact already absent');
    }
  }
  core.setOutput('eligible', String(plan.eligible));
  await core.summary.addRaw(JSON.stringify({...plan, mode: apply ? 'apply' : 'dry-run'})).write();
  return plan;
}

export function verifyAuditFiles(audit, files) {
  const hash = bytes => createHash('sha256').update(bytes).digest('hex');
  for (const [name, field] of [['manifest.json','manifestSha256'], ['build-info.json','buildInfoSha256'], ['checksums.json','checksumsSha256']]) {
    if (!files[name] || hash(files[name]) !== audit[field]) throw new Error('Audit checksum mismatch: ' + name);
  }
  const manifest = JSON.parse(files['manifest.json']), build = JSON.parse(files['build-info.json']);
  const checksums = JSON.parse(files['checksums.json']);
  if (manifest.statusCoverageAt !== audit.coverage || manifest.generatedAt !== audit.generatedAt ||
      build.sourceRevision !== audit.sourceRevision || build.generatedAt !== audit.generatedAt ||
      !Array.isArray(checksums) || checksums.length !== audit.fileCount ||
      checksums.reduce((n, f) => n + f.bytes, 0) !== audit.uncompressedBytes ||
      new Set(checksums.map(f => f.path)).size !== checksums.length ||
      checksums.some(f => !Number.isSafeInteger(f.bytes) || f.bytes < 0 || !/^[a-f0-9]{64}$/.test(f.sha256)))
    throw new Error('Inconsistent audit files');
}

export async function run(options, directory = 'audit-input') {
  const bytes = await readFile(directory + '/audit.json');
  if (bytes.length > 2 * 1024 * 1024) throw new Error('Oversized audit');
  const audit = JSON.parse(bytes), files = {};
  let size = bytes.length;
  for (const name of ['manifest.json', 'build-info.json', 'checksums.json']) {
    files[name] = await readFile(directory + '/' + name);
    size += files[name].length;
    if (size > 2 * 1024 * 1024) throw new Error('Oversized evidence');
  }
  verifyAuditFiles(audit, files);
  return cleanup({...options, audit});
}

// Read-only preparation. Old workflows lacking the named verification step are retained.
export async function prepare({github, context, core, sourceRunId = process.env.SOURCE_RUN_ID}) {
  if (context.workflow !== MAINTENANCE || `${context.repo.owner}/${context.repo.repo}` !== REPOSITORY)
    throw new Error('Unexpected audit context');
  const event = sourceEvent(context, sourceRunId), args = {...context.repo, run_id: event.id};
  const {data: source} = await github.rest.actions.getWorkflowRun(args);
  if (source.path !== WORKFLOW || source.head_branch !== 'main' || source.repository?.full_name !== REPOSITORY ||
      source.head_repository?.full_name !== REPOSITORY || source.status !== 'completed' ||
      (event.run_attempt && source.run_attempt !== event.run_attempt)) throw new Error('Source changed or not trusted');
  const jobs = await github.paginate('GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt_number}/jobs',
    {...args, attempt_number: source.run_attempt, per_page: 100});
  const artifacts = await github.paginate(github.rest.actions.listWorkflowRunArtifacts, {...args, per_page: 100});
  const pages = artifacts.filter(a => a.name === `ev-data-${source.run_attempt}` && !a.expired &&
    a.workflow_run?.id === source.id && a.workflow_run?.head_sha === source.head_sha);
  if (pages.length !== 1) {core.info('No unique Pages artifact; keep all artifacts');return;}
  if (source.conclusion !== 'success' || source.run_attempt !== 1 ||
      !['Deploy Pages', 'Verify published Pages bytes', 'Confirm the ledger only after verifying published files']
        .every(name => stepOutcome(jobs, name) === 'success')) {
    core.info('Failed, rerun or unverified publication; preserve all source artifacts');
    return;
  }
  core.setOutput('source_sha', source.head_sha);
  core.setOutput('source_attempt', String(source.run_attempt));
  core.setOutput('pages_id', String(pages[0].id));
  const receipts = artifacts.filter(a => a.name === `ev-receipt-${source.run_attempt}` && !a.expired);
  if (receipts.length === 1) core.setOutput('receipt_id', String(receipts[0].id));
  core.setOutput('publication', stepOutcome(jobs, 'Deploy Pages'));
  core.setOutput('verification', stepOutcome(jobs, 'Verify published Pages bytes'));
  core.setOutput('receipt_confirmed', stepOutcome(jobs, 'Confirm the ledger only after verifying published files'));
}
