"""Bounded Actions-only EV status trial. No production snapshot writes."""
import gzip
import hashlib
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

from server.client import CallBudget, CollectionError, OpenDataClient, atomic_json, iso, utcnow
from server.collector import Collector, parse_iso, record_key, text, timestamp
from server.http_server import positive_environment


def require(ok, code):
    if not ok:
        raise CollectionError(code, "Cadence trial rejected an invalid batch")


def window(age):
    require(0 <= age < 600, 'BASE_REQUIRED')
    return min(10, max(2, math.ceil((age + 20) / 60)))


def project(rows):
    result = {}
    for row in rows:
        key = record_key(row)
        stamp = timestamp(row.get("statUpdDt"))
        status = text(row.get("stat"))
        require(status and stamp, "INVALID_STATUS")
        require(key not in result, "DUPLICATE_STATUS")
        result[key] = [stamp, status, text(row.get("busiId"))]
    return result


def delta(state, rows, corrections=None):
    changes = {}
    for key, (stamp, status, operator) in rows.items():
        require(key in state, 'BASE_REQUIRED')
        old, code, owner = state[key]
        require(not (owner and operator and owner != operator), 'ID_COLLISION')
        if stamp < old:
            continue
        if stamp == old and status != code:
            # Only the isolated, ordered trial opts into recording this ambiguity.
            # Production _delta retains the newest observation even on equal timestamps.
            require(corrections is not None, 'STATUS_CONFLICT')
            corrections[key] = [stamp, status, operator or owner]
        if stamp > old:
            changes[key] = [stamp, status, operator or owner]
    return changes


def save(folder, name, obj):
    data = gzip.compress(json.dumps(obj, separators=(',', ':')).encode(), compresslevel=1, mtime=0)
    path = folder / name
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(data)
    tmp.replace(path)
    return {'name': name, 'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}


def read(folder, item):
    raw = (folder / item['name']).read_bytes()
    require(hashlib.sha256(raw).hexdigest() == item['sha256'], 'BAD_DIGEST')
    return json.loads(gzip.decompress(raw))


def replay(folder, index):
    base = read(folder, index['base'])
    require(base['generation'] == index['generation'], 'BAD_BASE')
    state = base['rows']
    coverage = base['coverage']
    for seq, item in enumerate(index['deltas'], 1):
        patch = read(folder, item)
        require(patch['generation'] == index['generation'] and patch['seq'] == seq
                and patch['previous'] == coverage and patch['coverage'] > coverage, 'PATCH_GAP')
        require(delta(state, patch['rows']) == patch['rows'], 'STALE_PATCH')
        corrections = patch.get('corrections', {})
        verified = {}
        require(not corrections.keys() & patch['rows'].keys(), 'PATCH_OVERLAP')
        require(not delta(state, corrections, verified) and verified == corrections, 'BAD_CORRECTION')
        state.update(patch['rows'])
        state.update(corrections)
        coverage = patch['coverage']
    require(coverage == index['coverage'], 'PATCH_GAP')
    return state


def advance(folder, index, state, changes, coverage, corrections=None):
    corrections = corrections or {}
    seq = len(index['deltas']) + 1
    require(coverage > index['coverage'], 'CLOCK_REVERSED')
    patch = dict(generation=index['generation'], seq=seq, previous=index['coverage'],
                 coverage=coverage, rows=changes, corrections=corrections)
    entry = save(folder, f"{index['cadence']}-{seq}.json.gz", patch)
    require(read(folder, entry) == patch, 'WRITE_MISMATCH')
    updated = {**index, 'coverage': coverage, 'deltas': index['deltas'] + [entry]}
    atomic_json(folder / f"{index['cadence']}.json", updated)
    state.update(changes)
    state.update(corrections)
    return updated, entry['bytes']


class RecordedInput:
    """Replay one observed batch, without access to the API or its key."""
    def __init__(self, batch):
        self.batch = batch

    def fetch_all(self, operation, **params):
        require(operation == 'getChargerStatus', 'BAD_OPERATION')
        return self.batch


def compare_reference(folder, snapshot, batches, restored):
    # Untouched keys must still equal the original BASE (also checked by replay).
    # Give the production merger only the relevant inventory, never write its output.
    keys = {record_key(row) for batch in batches for row in batch.items}
    state = dict(statusCoverageAt=snapshot['statusCoverageAt'],
                 rows={key: snapshot['rows'][key] for key in keys})
    for batch in batches:
        reference = Collector(RecordedInput(batch), output_dir=folder, state_dir=folder)
        state, _ = reference._delta(state)
    differences = 0
    for key, row in state['rows'].items():
        expected = [timestamp(row.get('statUpdDt')) or '', text(row.get('stat')) or '0',
                    text(row.get('busiId'))]
        differences += restored.get(key) != expected
    return dict(compared=len(keys), different=differences)


def trial(client, folder, base, generation, coverage, *, snapshot=None, slots=5, now=utcnow,
          clock=time.monotonic, sleep=time.sleep):
    # Compare identical even samples. An extra odd sample is visible only to the 30 s reader.
    initial = save(folder, 'base.json.gz', dict(generation=generation, coverage=coverage, rows=base))
    states = {30: base.copy(), 60: base.copy()}
    indices = {n: dict(generation=generation, base=initial, cadence=n, coverage=coverage,
                       deltas=[]) for n in states}
    report = dict(baseRows=len(base), baseBytes=initial['bytes'], samples=[], pairs=[])
    accepted = {30: [], 60: []}
    anchor = clock()
    middle = None
    for i in range(slots):
        target = anchor + i * 30
        sleep(max(0, target - clock()))
        started = clock()
        sample = dict(slot=i, offset=round(started-anchor, 3))
        report['samples'].append(sample)
        if i % 2:
            middle = None
        try:
            require(started-target < 2, 'SLOT_MISSED')
            active = [30] if i % 2 else [30, 60]
            prior = min(parse_iso(indices[n]['coverage']) for n in active)
            period = window((now()-prior).total_seconds())
            sample['period'] = period
            batch = client.fetch_all('getChargerStatus', period=period)
            sample.update(pages=batch.pages, rows=len(batch.items), at=iso(batch.started_at),
                          fetchSeconds=round(clock()-started, 3))
            require(batch.total_count == len(batch.items), 'PAGE_MISMATCH')
            require((batch.completed_at-prior).total_seconds() <= period*60, 'STATUS_GAP')
            rows = project(batch.items)
            corrections = {n: {} for n in active}
            changes = {n: delta(states[n], rows, corrections[n]) for n in active}
            transitions = {k for k,v in changes[30].items() if states[30][k][1] != v[1]}
            for n in active:
                changed = sum(states[n][k][1] != v[1] for k, v in changes[n].items())
                indices[n], size = advance(folder, indices[n], states[n], changes[n], sample['at'], corrections[n])
                sample[str(n)] = dict(delta=len(changes[n]), statusChanges=changed,
                                      corrections=len(corrections[n]), bytes=size)
            if snapshot is not None:
                for n in active:
                    accepted[n].append(batch)
            finished = clock()
            sample.update(readySeconds=round(finished-started, 3), ok=True)
            if i % 2:
                middle = (changes[30], finished, transitions)
            elif i and middle is not None and report['samples'][i-2].get('ok'):
                earlier, ready, transitions = middle
                same = {k for k,v in earlier.items() if changes[60].get(k) == v}
                report['pairs'].append(dict(slot=i, confirmedEarlier=len(same),
                    earlierStatusChanges=len(transitions & same),
                    leadSeconds=round(finished-ready, 3), otherIntermediate=len(earlier)-len(same)))
            if not i % 2:
                sample['differentAtBoundary'] = sum(v != states[60][k] for k,v in states[30].items())
        except CollectionError as exc:
            sample.update(ok=False, error=exc.code)
            if exc.code in {'BASE_REQUIRED','DAILY_BUDGET_EXCEEDED','RUN_BUDGET_EXCEEDED',
                            'INVALID_LEDGER','UNCONFIGURED','22','30','WRITE_MISMATCH'}:
                break
        finally:
            if hasattr(client, 'page_seconds') and 'period' in sample:
                sample['pageSeconds'] = client.page_seconds
            print('EV sample', json.dumps(sample), flush=True)
    if any(not idx['deltas'] for idx in indices.values()):
        # Preserve the failing sample codes instead of masking them as a replay failure.
        report.update(replayed=False, complete=False)
        return report
    for n in states:
        idx = folder / f'{n}.json'
        require(idx.exists(), 'REPLAY_FAILED')
        restored = replay(folder, json.loads(idx.read_text()))
        require(restored == states[n], 'REPLAY_FAILED')
        if snapshot is not None:
            check = compare_reference(folder, snapshot, accepted[n], restored)
            report.setdefault('reference', {})[str(n)] = check
        del restored
    report['replayed'] = True
    report['sameTimestampCorrections'] = {
        str(n): sum(s.get(str(n), {}).get('corrections', 0) for s in report['samples'])
        for n in states
    }
    report['requiresReview'] = any(report['sameTimestampCorrections'].values())
    report['complete'] = (all(c['different'] == 0 for c in report.get('reference', {}).values())
                          and len(report['pairs']) == slots//2 and len(report['samples']) == slots
                          and all(s.get('ok') and s['readySeconds'] < 30
                                  and not s.get('differentAtBoundary') for s in report['samples']))
    return report


class TimedClient(OpenDataClient):
    """Time the public API page and parsing without logging URLs or response bodies."""
    def fetch_all(self, operation, **params):
        self.page_seconds = []
        return super().fetch_all(operation, **params)

    def _page(self, operation, page_no, parameters):
        start = time.monotonic()
        try:
            return super()._page(operation, page_no, parameters)
        finally:
            self.page_seconds.append(round(time.monotonic()-start, 3))


def main(run_trial=trial):
    cache = Path('.cache/evchargingstation')
    ledger = cache / 'budget.json'
    require(ledger.is_file(), 'NO_LEDGER')
    # Share the existing KST ledger, reserve headroom for an entire normal run.
    limit = positive_environment('MAX_API_CALLS_PER_RUN', 100)
    daily = positive_environment('MAX_API_CALLS_PER_DAY', 30000)
    spent = int(os.environ['PRIMARY_CALLS'])
    require(0 <= spent < limit and daily > limit, 'NO_HEADROOM')
    budget = CallBudget(per_run=min(15, limit-spent), per_day=daily-limit, ledger=ledger)
    options = (dict(retries=0, timeout=18) if run_trial is trial else
               dict(retries=2, timeout=18, status_page_size=9999, network_retry_timeout=14))
    client = TimedClient(os.environ['DATA_GO_KR_SERVICE_KEY'], budget=budget,
                         page_size=9999, **options)
    snapshot = json.loads((cache/'state.json').read_bytes())
    require(snapshot.get('schemaVersion') == 1 and snapshot.get('rows')
            and not snapshot.get('needsFullRefresh'), 'BASE_REQUIRED')
    generation = snapshot['releaseId']
    coverage = snapshot['statusCoverageAt']
    base = {k: [timestamp(r.get('statUpdDt')) or '', text(r.get('stat')) or '0', text(r.get('busiId'))]
            for k,r in snapshot['rows'].items() if text(r.get('delYn')).upper() != 'Y'}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            report = run_trial(client, Path(tmp), base, generation, coverage, snapshot=snapshot)
        report['calls'] = budget.used
        public = {k: v for k, v in report.items() if k != 'correctionHistory'}
        print('EV cadence result', json.dumps(public), flush=True)
        atomic_json(Path('cadence-summary.json'), report)
        return 0 if report['complete'] else 1
    finally:
        print('EV probe calls', budget.used, flush=True)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        # Never log the upstream URL, response, API key, or charger IDs.
        print('EV cadence failed', exc.code if isinstance(exc, CollectionError) else type(exc).__name__)
        sys.exit(1)
