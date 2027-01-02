import {gunzipSync} from 'node:zlib';
import {registryPath,manifestSlots} from '../lib/registry-release.js';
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

// Only a shared station coverage timestamp identifies a stale public shard.
// Per-charger change times can legitimately be much older.
function publicCoverage(path, received) {
  let data;
  try { data = JSON.parse(received); } catch { return; }
  if (data?.schemaVersion !== 1) return;
  if (path === 'manifest.json') return data.mode === 'snapshot' ? data.statusCoverageAt : undefined;
  if (!registries.includes(path) || !data.stations || Array.isArray(data.stations)) return;
  const stations = Object.values(data.stations);
  const stamp = stations[0]?.[2];
  if (stations.length && stations.every(row => Array.isArray(row) && row[2] === stamp)) return stamp;
}

const origin = 'https://ev.softm.net';

// A collection-attempt file is operational metadata, not proof of publication.
// The timestamp must come from the exact bounded schema written by
// record_collection_attempt.py. Unknown bytes and same-time changes are not lag.
function attemptTime(bytes) {
  try {
    const meta = JSON.parse(bytes);
    if (!meta || Object.keys(meta).sort().join(',') !== 'attemptedAt,code,schemaVersion,status'
        || meta.schemaVersion !== 1 || typeof meta.attemptedAt !== 'string'
        || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(meta.attemptedAt)
        || !((meta.status === 'success' && meta.code === null)
          || (meta.status === 'error' && typeof meta.code === 'string' && /^[A-Z][A-Z0-9_]{0,63}$/.test(meta.code)))) {
      return NaN;
    }
    const value = Date.parse(meta.attemptedAt);
    return Number.isFinite(value) && new Date(value).toISOString().slice(0,19) === meta.attemptedAt.slice(0,19)
      ? value : NaN;
  } catch { return NaN; }
}

// Shared deadline for the whole publication. Retry only the public copy,
// never the provider request. Keep the receipt blocked until every byte matches.
export async function verifyPages({
  read = path => readFile('.pages/data/' + path),
  request = fetch, sleep = wait, now = Date.now,
  warn = console.warn, budgetMs = 150_000, staleUntil, previous, onExpiredPublic
} = {}) {
  const manifest = await read('manifest.json');
  const expected = JSON.parse(manifest);
  // Verify the content and registry shards before checking the attempt metadata.
  // A stale attempt can only preserve cadence after those bytes are confirmed.
  const paths = ['manifest.json', 'fees.json', expected.regions[0].path,
    expected.searchIndex.path, ...registries, 'collection-attempt.json', 'manifest.json'];
  const start = now();
  const deadline = start + budgetMs;
  let query = 0;
  let manifestPath = 'manifest.json';
  const fresh = () => {
    const age = now() - Date.parse(expected.statusCoverageAt);
    return age >= 0 && age < 600_000 && now() < deadline;
  };
  // An alternate public URL must yield this build's exact bytes. Limit all
  // fallback requests to the existing verification and handoff window.
  async function recover(path, candidates, bytes) {
    for (const alt of candidates) {
      const left = Math.min(deadline, staleUntil > 0 ? staleUntil : deadline) - now();
      if (!alt || !fresh() || left <= 0) return;
      try {
        let data = await publicBytes(alt, Math.min(left, 5000));
        if (alt.endsWith('.gz') && data[0] === 31 && data[1] === 139)
          data = gunzipSync(data, {maxOutputLength:bytes.length});
        if (bytes.equals(data) && fresh()) {
          warn('EV public cache recovery', path, alt);
          return alt;
        }
      } catch { /* Preserve the original retry and cutoff on unverified copies. */ }
    }
  }
  async function publicBytes(path, remaining) {
    const res = await request(DATA_ROOT + path + '?verify=' + now() + '-' + query++, {
      headers: {Origin: origin}, redirect: 'error', cache: 'no-store',
      signal: AbortSignal.timeout(Math.min(30_000, remaining))
    });
    assert.ok(res.ok && ['*', origin].includes(res.headers.get('access-control-allow-origin')),
      'HTTP or CORS error at ' + path);
    const received = Buffer.from(await res.arrayBuffer());
    // #1419 and #1422: a retry can expose data older than the last receipt.
    // Do not change the retry budget, byte checks or publication decision.
    if (onExpiredPublic && (path === 'manifest.json' || registries.includes(path))) {
      const coverage = publicCoverage(path, received);
      if (typeof coverage === 'string') {
        const ageMs = now() - Date.parse(coverage);
        if (Number.isSafeInteger(ageMs) && ageMs >= 600_000) onExpiredPublic(ageMs, path);
      }
    }
    return received;
  }
  for (const [index, path] of paths.entries()) {
    const bytes = path === 'manifest.json' ? manifest : await read(path);
    for (let attempt = 1; ; attempt++) {
      const delay = Math.min(15_000, 5000 * attempt);
      const remaining = deadline - now();
      assert.ok(remaining > 0, 'Pages verification timed out at ' + path);
      try {
        const received = await publicBytes(path === 'manifest.json' ? manifestPath : path, remaining);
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
              if (registryPath(expected,'00')) {
                const alt = await recover(path, manifestSlots(now()), bytes);
                if (alt) {
                  manifestPath = alt; // Recheck this exact URL after all children.
                  break;
                }
              }
              throw new StalePublication('Different data at ' + path + detail);
            }
          }
          if (path === 'collection-attempt.json') {
            const expectedAttempt = attemptTime(bytes);
            const observedAttempt = attemptTime(received);
            const coverage = Date.parse(expected.statusCoverageAt);
            const nowMs = now();
            const stamp = value => Number.isFinite(value) ? new Date(value).toISOString() : 'invalid';
            detail = ' expected=' + stamp(expectedAttempt) + ' observed=' + stamp(observedAttempt);
            // #1201: even after the manifest and data converge, GitHub Pages can
            // serve a much older attempt record. Keep verification failed and
            // do NOT confirm a receipt. Only the normal successor may continue,
            // after rechecking that the manifest itself did not roll back.
            if (expected.schemaVersion === 1 && expected.mode === 'snapshot' &&
                Number.isFinite(observedAttempt) && Number.isFinite(coverage) &&
                expectedAttempt >= coverage && observedAttempt < coverage &&
                Number.isSafeInteger(staleUntil) && staleUntil > 0 &&
                nowMs + delay >= Math.min(deadline, staleUntil)) {
              const left = deadline - nowMs;
              if (left > 0 && manifest.equals(await publicBytes(manifestPath, Math.min(left, 5000)))
                  && now() <= deadline) {
                throw new StalePublication('Different data at ' + path + detail);
              }
            }
          }
          if (registries.includes(path)) {
            const hash = digest(received);
            detail = ' expectedSha256=' + digest(bytes) + ' observedSha256=' + hash;
            // #1131: a mutable registry may lag an already current manifest.
            // Only the exact last confirmed shard is evidence of propagation lag.
            if (Number.isSafeInteger(staleUntil) && staleUntil > 0 &&
                previous?.published === true && previous.outcome === 'success' &&
                Date.parse(previous.coverage) < Date.parse(expected.statusCoverageAt) &&
                previous.registrySha256?.[path] === hash) {
              const alt = registryPath(expected, path.slice('status-v1/'.length, -5));
              if (await recover(path, [alt], bytes)) break;
              if (now() + delay < Math.min(deadline, staleUntil)) throw new Error('Different data at ' + path + detail);
              const left = deadline - now();
              if (left > 0 && manifest.equals(await publicBytes(manifestPath, Math.min(left, 5000)))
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
export async function verifyPublication(options, output = process.env.GITHUB_OUTPUT, envFile) {
  let expiredAgeMs = 0;
  try {
    const generatedAt = await verifyPages({...options, onExpiredPublic(ageMs, path) {
      expiredAgeMs = Math.max(expiredAgeMs, ageMs);
      console.warn('EV expired public coverage', JSON.stringify({path, ageMs}));
    }});
    // Send only a validated number to the receipt step of this deploy job.
    if (expiredAgeMs && envFile) {
      await appendFile(envFile, 'EV_EXPIRED_PUBLIC_AGE_MS=' + expiredAgeMs + '\n');
    }
    return generatedAt;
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
  console.log('Pages verified', DATA_ROOT, await verifyPublication({staleUntil, previous}, process.env.GITHUB_OUTPUT, process.env.GITHUB_ENV));
}
