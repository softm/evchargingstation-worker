import {strict as assert} from 'node:assert';
import {setTimeout as wait} from 'node:timers/promises';
import {appendFile, readFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {DATA_ROOT} from '../lib/data-root.js';

class StalePublication extends Error {}

const registries = ['status-v1/00.json', 'status-v1/ff.json'];
const digest = bytes => createHash('sha256').update(bytes).digest('hex');

// Called only after the exact public bytes have passed verification.
export async function registryDigests(read = path => readFile('.pages/data/' + path)) {
  return Object.fromEntries(await Promise.all(registries.map(async path => [path, digest(await read(path))])));
}

const origin = 'https://ev.softm.net';

// Shared deadline for the whole publication. Retry only the public copy,
// never the provider request. Keep the receipt blocked until every byte matches.
export async function verifyPages({
  read = path => readFile('.pages/data/' + path),
  request = fetch, sleep = wait, now = Date.now,
  warn = console.warn, budgetMs = 150_000, staleUntil, previous
} = {}) {
  const manifest = await read('manifest.json');
  const expected = JSON.parse(manifest);
  const paths = ['manifest.json', 'collection-attempt.json', 'fees.json',
    expected.regions[0].path, expected.searchIndex.path, ...registries, 'manifest.json'];
  const start = now();
  const deadline = start + budgetMs;
  let query = 0;
  async function publicBytes(path, remaining) {
    const res = await request(DATA_ROOT + path + '?verify=' + now() + '-' + query++, {
      headers: {Origin: origin}, redirect: 'error', cache: 'no-store',
      signal: AbortSignal.timeout(Math.min(30_000, remaining))
    });
    assert.ok(res.ok && ['*', origin].includes(res.headers.get('access-control-allow-origin')),
      'HTTP or CORS error at ' + path);
    return Buffer.from(await res.arrayBuffer());
  }
  for (const [index, path] of paths.entries()) {
    const bytes = path === 'manifest.json' ? manifest : await read(path);
    for (let attempt = 1; ; attempt++) {
      const delay = Math.min(15_000, 5000 * attempt);
      const remaining = deadline - now();
      assert.ok(remaining > 0, 'Pages verification timed out at ' + path);
      try {
        const received = await publicBytes(path, remaining);
        if (!bytes.equals(received)) {
          let detail = '';
          if (path === 'manifest.json') {
            let observed;
            let snapshot;
            try { snapshot = JSON.parse(received); } catch {}
            observed = snapshot?.generatedAt;
            const stamp = Date.parse(observed);
            detail = ' expected=' + expected.generatedAt + ' observed=' +
              (Number.isFinite(stamp) ? new Date(stamp).toISOString() : 'invalid');
            if (index === 0 && snapshot?.schemaVersion === 1 && snapshot.mode === 'snapshot' &&
                typeof observed === 'string' && stamp < Date.parse(expected.generatedAt) &&
                Date.parse(snapshot.statusCoverageAt) < Date.parse(expected.statusCoverageAt) &&
                snapshot.totalStations > 0 && Array.isArray(snapshot.regions) && snapshot.regions.length) {
              throw new StalePublication('Different data at ' + path + detail);
            }
          }
          if (registries.includes(path)) {
            const hash = digest(received);
            detail = ' expectedSha256=' + digest(bytes) + ' observedSha256=' + hash;
            // #1131: a mutable registry may lag an already current manifest.
            // Only the exact last confirmed shard is evidence of propagation lag.
            const nowMs = now();
            if (Number.isSafeInteger(staleUntil) && staleUntil > 0 &&
                previous?.published === true && previous.outcome === 'success' &&
                Date.parse(previous.coverage) < Date.parse(expected.statusCoverageAt) &&
                previous.registrySha256?.[path] === hash &&
                nowMs + delay >= Math.min(deadline, staleUntil)) {
              const left = deadline - nowMs;
              if (left > 0 && manifest.equals(await publicBytes('manifest.json', Math.min(left, 5000)))
                  && now() <= deadline) {
                throw new StalePublication('Different data at ' + path + detail + ' prior=' + previous.coverage);
              }
            }
          }
          throw new Error('Different data at ' + path + detail);
        }
        assert.ok(now() <= deadline, 'Pages verification timed out at ' + path);
        break;
      } catch (error) {
        if (now() + delay >= deadline) throw error;
        // Only proven publication lag allows the existing successor.
        // Do not sleep across its setup window or confirm an unverified release.
        if (error instanceof StalePublication && Number.isSafeInteger(staleUntil)
            && staleUntil > 0 && now() + delay >= staleUntil) {
          warn('Stale Pages copy at successor cutoff', attempt, now() - start, error.message);
          throw error;
        }
        warn('Pages verification retry', path, attempt, now() - start, error.message);
        await sleep(delay);
      }
    }
  }
  return expected.generatedAt;
}

// Signal only publication lag. The failed step must still prevent a receipt.
export async function verifyPublication(options, output = process.env.GITHUB_OUTPUT) {
  try {
    return await verifyPages(options);
  } catch (error) {
    if (error instanceof StalePublication && output) {
      await appendFile(output, 'stale_pages=true\n');
    }
    throw error;
  }
}

if (import.meta.main) {
  const staleUntil = Number(process.env.EV_STALE_UNTIL_MS);
  let previous;
  if (staleUntil > 0) {
    try {
      previous = JSON.parse(await readFile('.cache/ev-receipts.json', 'utf8')).at(-1);
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
    }
  }
  console.log('Pages verified', DATA_ROOT, await verifyPublication({staleUntil, previous}));
}
