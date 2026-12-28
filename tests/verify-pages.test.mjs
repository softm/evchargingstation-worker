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
