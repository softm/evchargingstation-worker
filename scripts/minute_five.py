"""Five real observations at fixed minute offsets. No production writes."""
import json
import sys
import time

from scripts.correction_history import Observation, counts
from scripts.cadence import (advance, compare_reference, delta, main, project,
                             replay, require, save, window)
from server.client import CollectionError, iso, utcnow
from server.collector import parse_iso


def collect(client, folder, base, generation, coverage, *, snapshot, now=utcnow,
            clock=time.monotonic, sleep=time.sleep):
    initial = save(folder, 'base.json.gz', dict(generation=generation, coverage=coverage, rows=base))
    state = base.copy()
    index = dict(generation=generation, base=initial, cadence=60, coverage=coverage, deltas=[])
    batches = []
    samples = []
    report = dict(mode='minute-five', generation=generation, samples=samples,
                  complete=False, replayed=False, published=False, requiresReview=False)
    last_slot = None
    history = report['correctionHistory'] = []
    anchor = clock()
    for i in range(5):
        audit = Observation(history, i)
        target = anchor + 60 * i
        sleep(max(0, target - clock()))
        started = clock()
        sample = dict(slot=i, offset=round(started-anchor, 3), ok=False)
        samples.append(sample)
        try:
            require(0 <= started-target < 2, 'SLOT_MISSED')
            prior = parse_iso(index['coverage'])
            period = window((now()-prior).total_seconds())
            sample.update(period=period, attemptedAt=iso(now()))
            batch = client.fetch_all('getChargerStatus', period=period)
            sample.update(at=iso(batch.started_at), completedAt=iso(batch.completed_at),
                          pages=batch.pages, rows=len(batch.items))
            require(batch.total_count == len(batch.items), 'PAGE_MISMATCH')
            require((batch.completed_at-prior).total_seconds() <= period*60, 'STATUS_GAP')
            if batches:
                gap = (batch.started_at-batches[-1].started_at).total_seconds()
                sample['intervalSeconds'] = gap
                require(abs(gap-60*(i-last_slot)) < 2, 'INTERVAL_MISSED')
            # As in the production merger, preserve arrival order on timestamp ties.
            # Keep these observations separate from newer rows for replay and review.
            corrections = {}
            incoming = project(batch.items)
            changes = delta(state, incoming, corrections)
            audit.record(batch, state, incoming, corrections, 'primary')
            sample['sameTimestampCorrections'] = len(corrections)
            if corrections:
                report['requiresReview'] = True
            index, size = advance(folder, index, state, changes, sample['at'], corrections)
            batches.append(batch)
            last_slot = i
            elapsed = clock()-started
            sample.update(delta=len(changes), bytes=size, readySeconds=round(elapsed, 3))
            require(elapsed < 60, 'SLOT_OVERRUN')
            sample['ok'] = True
        except CollectionError as exc:
            sample['error'] = exc.code
            # Keep the original minute clock. Never count a recovered window
            # as evidence that the failed minute itself succeeded.
            if exc.code == 'NETWORK_ERROR' and clock()-started < 60:
                continue
            return report
        finally:
            audit.finish(sample)
            report['auditCounts'] = counts(history)
            print('EV minute', json.dumps(sample), flush=True)
    if not batches:
        return report
    restored = replay(folder, json.loads((folder/'60.json').read_text()))
    require(restored == state, 'REPLAY_FAILED')
    report['replayed'] = True
    report['reference'] = compare_reference(folder, snapshot, batches, restored)
    report['complete'] = len(batches) == 5 and report['reference']['different'] == 0
    return report


if __name__ == '__main__':
    try:
        sys.exit(main(collect))
    except Exception as exc:
        print('EV minute failed', exc.code if isinstance(exc, CollectionError) else type(exc).__name__)
        sys.exit(1)
