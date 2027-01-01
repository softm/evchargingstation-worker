import {test} from 'node:test';
import assert from 'node:assert/strict';
import {verifyPages} from '../scripts/verify-pages.mjs';

const current = JSON.stringify({generatedAt: '2026-12-28T02:35:37Z',
  regions: [{path: 'regions/11.json.gz'}], searchIndex: {path: 'search.json.gz'}});
const old = JSON.stringify({generatedAt: '2026-12-28T02:30:18Z'});
function fixture(change) {
  let time = 0;
  const calls = [], warnings = [];
  const file = path => path === 'manifest.json' ? current : path;
  const options = {
    now: () => time, sleep: async ms => { time += ms; },
    read: async path => Buffer.from(file(path)),
    warn: (...args) => warnings.push(args.join(' ')),
    request: async (url, opt) => {
      assert.equal(new URL(url).origin, 'https://softm.github.io');
      assert.equal(opt.cache, 'no-store');
      const path = new URL(url).pathname.split('/data/')[1];
      calls.push(path);
      const override = change(path, time, calls);
      return override instanceof Response ? override : new Response(override ?? file(path), {
        headers: {'access-control-allow-origin': '*'}
      });
    }
  };
  return {options, calls, warnings, elapsed: () => time};
}

test('a stale edge for 45 seconds can converge without repeating upstream collection', async () => {
  const f = fixture((path, t) => path === 'manifest.json' && t < 45000 ? old : undefined);
  assert.equal(await verifyPages(f.options), JSON.parse(current).generatedAt);
  assert.equal(f.elapsed(), 45000);
  assert.match(f.warnings[0], /expected=.*02:35:37Z observed=.*02:30:18/);
  assert.equal(f.calls.at(-1), 'manifest.json');
  assert.equal(new Set(f.calls).size, 7);
});
test('permanently stale manifest fails and never verifies a child', async () => {
  const f = fixture(() => old);
  await assert.rejects(verifyPages(f.options), /Different data at manifest/);
  assert.ok(f.elapsed() <= 150000);
  assert.deepEqual([...new Set(f.calls)], ['manifest.json']);
});
test('changed manifest after the child files blocks the receipt', async () => {
  const f = fixture((path, t, calls) => path === 'manifest.json' && calls.length > 1 ? old : undefined);
  await assert.rejects(verifyPages(f.options), /Different data at manifest/);
});
test('stale registry and failed CORS checks must never pass', async () => {
  for (const value of ['corrupt', new Response('status-v1/ff.json')]) {
    const f = fixture(path => path === 'status-v1/ff.json' ? value : undefined);
    await assert.rejects(verifyPages(f.options), /status-v1\/ff.json/);
  }
});
test('late files share the same time limit', async () => {
  const f = fixture((path, t) => (t < 105000 || path === 'fees.json') ? 'stale' : undefined);
  await assert.rejects(verifyPages(f.options), /fees.json/);
  assert.ok(f.elapsed() <= 150000);
});

import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {verifyPublication} from '../scripts/verify-pages.mjs';

test('only publication lag signals a normal successor while still failing verification', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'ev-verify-'));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const output = join(dir, 'out');
  const expected = {...JSON.parse(current), schemaVersion:1, mode:'snapshot',
    statusCoverageAt:'2026-12-28T02:35:00Z', totalStations:10};
  const stale = {...expected, ...JSON.parse(old), statusCoverageAt:'2026-12-28T02:30:00Z'};
  for (const [name, remote] of [
    ['lag', stale], ['rollback', stale], ['malformed', {}],
    ['same', {...expected, totalStations:12}], ['future', {...stale, generatedAt:'2026-12-28T03:00:00Z'}],
    ['coverage', {...stale, statusCoverageAt:expected.statusCoverageAt}], ['cors', stale],
    ['registry', stale], ['recovered', stale]
  ]) {
    await writeFile(output, '');
    const f = fixture((path, time, calls) => {
      if (name === 'cors') return new Response(JSON.stringify(remote));
      if (name === 'registry' && path === 'status-v1/ff.json') return 'corrupt';
      if (path !== 'manifest.json') return;
      if (name === 'registry' || (name === 'rollback' && calls.length === 1) ||
          (name === 'recovered' && time > 0)) return JSON.stringify(expected);
      return JSON.stringify(remote);
    });
    const read = f.options.read;
    f.options.read = path => path === 'manifest.json' ? Buffer.from(JSON.stringify(expected)) : read(path);
    const result = verifyPublication(f.options, output);
    if (name === 'recovered') assert.equal(await result, expected.generatedAt);
    else await assert.rejects(result, /Different data|HTTP or CORS/);
    assert.equal(await readFile(output, 'utf8'), name === 'lag' ? 'stale_pages=true\n' : '', name);
  }
});

test('run 791 leaves successor setup time without certifying a stale publication', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'ev-791-'));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const output = join(dir, 'out');
  const expected = {...JSON.parse(current), schemaVersion:1, mode:'snapshot',
    generatedAt:'2026-12-30T19:29:17Z', statusCoverageAt:'2026-12-30T19:28:29Z', totalStations:101882};
  const stale = {...expected, generatedAt:'2026-12-30T19:23:46Z', statusCoverageAt:'2026-12-30T19:23:18Z'};
  const start = Date.parse('2026-12-30T19:31:02.595Z');
  const stop = Date.parse(expected.statusCoverageAt) + (300 - 25 - 15) * 1000;
  for (const mode of ['lag', 'expired', 'converged', 'corrupt', 'rollback', 'no-successor']) {
    await writeFile(output, '');
    const f = fixture((path, elapsed, calls) => {
      if (path !== 'manifest.json') return;
      if (mode === 'corrupt') return '{}';
      if ((mode === 'converged' && elapsed >= 90000) ||
          (mode === 'rollback' && calls.length === 1)) return JSON.stringify(expected);
      return JSON.stringify(stale);
    });
    const read = f.options.read;
    f.options.read = path => path === 'manifest.json' ? Buffer.from(JSON.stringify(expected)) : read(path);
    f.options.now = () => start + f.elapsed();
    if (mode !== 'no-successor') f.options.staleUntil = mode === 'expired' ? start-1 : stop;
    const result = verifyPublication(f.options, output);
    if (mode === 'converged') {
      assert.equal(await result, expected.generatedAt);
      assert.equal(new Set(f.calls).size, 7);
    } else {
      await assert.rejects(result, /Different data at manifest/);
    }
    if (mode === 'lag') {
      assert.ok(f.elapsed() >= 90000 && start + f.elapsed() <= stop);
      assert.deepEqual([...new Set(f.calls)], ['manifest.json']);
    }
    if (mode === 'expired') assert.equal(f.calls.length, 1);
    if (['corrupt','rollback','no-successor'].includes(mode)) assert.equal(f.elapsed(), 135000);
    assert.equal(await readFile(output, 'utf8'),
      ['lag','expired','no-successor'].includes(mode) ? 'stale_pages=true\n' : '');
  }
});

import {createHash} from 'node:crypto';
test('1131: only an exact previously published registry can preserve the next slot', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'ev-1131-'));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const output = join(dir, 'out');
  const expected = {...JSON.parse(current), generatedAt:'2026-12-31T21:40:11Z',
    statusCoverageAt:'2026-12-31T21:39:36Z'};
  const coverage = '2026-12-31T21:34:27Z';
  const start = Date.parse('2026-12-31T21:42:10Z');
  const stop = Date.parse('2026-12-31T21:43:56Z');
  for (const shard of ['00', 'ff']) {
    const key = 'status-v1/'+shard+'.json';
    const prior = JSON.stringify({schemaVersion:1,stations:{JA110119:['11','JA',coverage,[['01','2',null]]]}});
    const hash = createHash('sha256').update(prior).digest('hex');
    for (const mode of ['lag','no-hash','wrong-path','corrupt','rollback','unpublished','same','newer','converged','no-cutoff','cors']) {
      await writeFile(output, '');
      const f = fixture((path, elapsed, calls) => {
        if (path === 'manifest.json') return mode === 'rollback' && calls.length > 1 ? old : JSON.stringify(expected);
        if (path !== key || (mode === 'converged' && elapsed >= 45000)) return;
        if (mode === 'cors') return new Response(prior);
        return mode === 'corrupt' ? prior+' ' : prior;
      });
      const read = f.options.read;
      f.options.read = path => path === 'manifest.json' ? Buffer.from(JSON.stringify(expected)) : read(path);
      f.options.now = () => start + f.elapsed();
      if (mode !== 'no-cutoff') f.options.staleUntil = stop;
      f.options.previous = {outcome:'success', published:mode !== 'unpublished',
        coverage:mode === 'same' ? expected.statusCoverageAt : mode === 'newer' ? '2026-12-31T21:45:00Z' : coverage,
        registrySha256:mode === 'no-hash' ? undefined : {[mode === 'wrong-path' ? 'other' : key]:hash}};
      const result = verifyPublication(f.options, output);
      if (mode === 'converged') assert.equal(await result, expected.generatedAt);
      else await assert.rejects(result, /Different data|HTTP or CORS/);
      assert.equal(await readFile(output,'utf8'), mode === 'lag' ? 'stale_pages=true\n' : '', mode);
      if (mode === 'lag') {
        assert.ok(f.elapsed() >= 90000 && start + f.elapsed() < stop);
        assert.equal(f.calls.at(-1), 'manifest.json');
      }
    }
  }
});

test('confirmed receipt digests bind each verified path to its own bytes', async () => {
  const {registryDigests} = await import('../scripts/verify-pages.mjs');
  const hashes = await registryDigests(async path => Buffer.from(path));
  assert.deepEqual(Object.keys(hashes), ['status-v1/00.json', 'status-v1/ff.json']);
  for (const [path, hash] of Object.entries(hashes)) {
    assert.equal(hash, createHash('sha256').update(path).digest('hex'));
  }
});

test('1201: strictly older attempt metadata may preserve cadence, never a publication receipt', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'ev-1201-'));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const output = join(dir, 'out');
  const expected = {...JSON.parse(current), schemaVersion:1, mode:'snapshot',
    generatedAt:'2027-01-01T02:58:43Z', statusCoverageAt:'2027-01-01T02:58:10Z'};
  const attempt = {schemaVersion:1, status:'success', code:null, attemptedAt:'2027-01-01T02:59:02.188641Z'};
  const older = {...attempt, attemptedAt:'2026-12-31T05:54:12.123456Z'};
  const start = Date.parse('2027-01-01T03:00:27.801Z');
  const stop = Date.parse('2027-01-01T03:02:30Z');
  for (const mode of ['lag','old-error','converged','same-time','after-coverage','future','corrupt',
      'unknown','bad-code','bad-date','rollback','corrupt-registry','cors','no-cutoff','bad-local','expired']) {
    await writeFile(output, '');
    const prior = mode === 'same-time' ? {...attempt, status:'error', code:'NETWORK_ERROR'}
      : mode === 'future' ? {...older, attemptedAt:'2027-01-01T03:05:00Z'}
      : mode === 'after-coverage' ? {...older, attemptedAt:'2027-01-01T02:58:30Z'}
      : mode === 'bad-date' ? {...older, attemptedAt:'2026-11-31T05:54:12Z'}
      : mode === 'unknown' ? {...older, extra:1}
      : mode === 'bad-code' ? {...older, status:'error', code:'invalid'}
      : mode === 'old-error' ? {...older, status:'error', code:'NETWORK_ERROR'} : older;
    const local = mode === 'bad-local' ? {...attempt, attemptedAt:'2027-01-01T02:00:00Z'} : attempt;
    const f = fixture((path, elapsed, calls) => {
      if (path === 'manifest.json') return mode === 'rollback' && calls.length > 1 ? old : JSON.stringify(expected);
      if (mode === 'corrupt-registry' && path === 'status-v1/ff.json') return 'corrupt';
      if (path !== 'collection-attempt.json') return;
      if (mode === 'cors') return new Response(JSON.stringify(older));
      if (mode === 'corrupt') return 'not json';
      return JSON.stringify(mode === 'converged' && elapsed >= 45000 ? local : prior);
    });
    const read = f.options.read;
    f.options.read = path => path === 'manifest.json' ? Buffer.from(JSON.stringify(expected))
      : path === 'collection-attempt.json' ? Buffer.from(JSON.stringify(local)) : read(path);
    f.options.now = () => start + f.elapsed();
    if (mode !== 'no-cutoff') f.options.staleUntil = mode === 'expired' ? start-1 : stop;
    const result = verifyPublication(f.options, output);
    if (mode === 'converged') assert.equal(await result, expected.generatedAt);
    else await assert.rejects(result, /Different data|HTTP or CORS/);
    const recoverable = ['lag','old-error','expired'].includes(mode);
    assert.equal(await readFile(output,'utf8'), recoverable ? 'stale_pages=true\n' : '', mode);
    if (recoverable) {
      assert.equal(f.calls.at(-1), 'manifest.json');
      assert.ok(f.calls.indexOf('status-v1/ff.json') < f.calls.indexOf('collection-attempt.json'));
      assert.ok(start + f.elapsed() <= Math.max(start, stop));
    }
    if (mode === 'corrupt-registry') assert.ok(!f.calls.includes('collection-attempt.json'));
  }
});

import {retainReceipts} from '../scripts/gate.mjs';

test('1419: an expired public response breaks continuity even when the next retry succeeds', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'ev-1419-'));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const envFile = join(dir, 'env');
  const original = process.env;
  t.after(() => { process.env = original; });
  const start = Date.parse('2027-01-01T18:52:35.573Z');
  const expected = {...JSON.parse(current), schemaVersion:1, mode:'snapshot',
    generatedAt:'2027-01-01T18:50:51Z', statusCoverageAt:'2027-01-01T18:50:17Z', totalStations:101917};
  const prior = {...expected, generatedAt:'2027-01-01T18:45:38Z', statusCoverageAt:'2027-01-01T18:45:09Z'};
  const previous = {published:true, outcome:'success', run:'1418', coverage:prior.statusCoverageAt,
    freshness:{revision:'rev', count:54, since:1798812742215, verifiedMs:Date.parse('2027-01-01T18:47:26.600Z'),
      maxGapMs:438000, maxAgeMs:575917}};
  for (const age of [768573, 599999, 600000]) {
    await writeFile(envFile, '');
    const f = fixture((path, elapsed) => {
      if (path !== 'manifest.json') return;
      if (elapsed < 15000) return JSON.stringify(prior);
      if (elapsed === 15000) return JSON.stringify({...prior, generatedAt:'2027-01-01T18:40:47Z',
        statusCoverageAt:new Date(start + elapsed - age).toISOString()});
      return JSON.stringify(expected);
    });
    const read = f.options.read;
    f.options.read = path => path === 'manifest.json' ? Buffer.from(JSON.stringify(expected)) : read(path);
    f.options.now = () => start + f.elapsed();
    assert.equal(await verifyPublication(f.options, undefined, envFile), expected.generatedAt);
    assert.equal(f.calls.at(-1), 'manifest.json');
    const env = (await readFile(envFile, 'utf8')).trim();
    process.env = {...original, GITHUB_JOB:'deploy', GITHUB_RUN_ID:'1419', GITHUB_SHA:'rev'};
    delete process.env.EV_EXPIRED_PUBLIC_AGE_MS;
    if (env) {
      const [key, value] = env.split('=');
      process.env[key] = value;
    }
    const verified = Date.parse('2027-01-01T18:53:07.908Z');
    const row = {run:'1419', coverage:expected.statusCoverageAt, outcome:'success', published:true,
      originCalls:2, event:'workflow_dispatch'};
    const summary = retainReceipts([previous], row, verified).at(-1).freshness;
    const expired = age >= 600000;
    assert.equal(summary.ageMs, 478908);
    assert.equal(summary.gapMs, 308000);
    assert.equal(summary.expired, expired);
    assert.equal(summary.count, expired ? 1 : 55);
    assert.equal(summary.since, expired ? verified : previous.freshness.since);
    assert.equal(summary.expiredPublicAgeMs, expired ? age : undefined);
  }
});

test('1422: detect expired registry coverage, ignoring individual charger change times', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'ev-1422-'));
  t.after(() => rm(dir, {recursive:true, force:true}));
  const file = join(dir, 'env');
  const start = Date.parse('2027-01-01T19:07:58.153Z');
  for (const shard of ['00','ff']) {
    for (const age of [599999, 600000, 752153]) {
      await writeFile(file, '');
      const stamp = new Date(start - age).toISOString();
      const row = ['11', 'AA', stamp, [['01', '2', '2026-10-01T00:00:00Z']]];
      const prior = JSON.stringify({schemaVersion:1, stations:{AA:row, BB:row}});
      const f = fixture((path, elapsed) =>
        path === 'status-v1/'+shard+'.json' && !elapsed ? prior : undefined);
      f.options.now = () => start + f.elapsed();
      await verifyPublication(f.options, undefined, file);
      assert.equal(await readFile(file, 'utf8'), age >= 600000 ? 'EV_EXPIRED_PUBLIC_AGE_MS='+age+'\n' : '');
    }
  }
});
