"""One bounded, read-only 24-hour shadow run. Never publish a trial snapshot."""
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.cadence import compare_reference, delta, project, read, require, save, window
from server.client import CallBudget, CollectionError, KST, OpenDataClient, iso, utcnow
from server.collector import parse_iso, text, timestamp

ROOT = Path('.minute-shadow')
LAST = 1440
WIDTH = 288
RESERVE = (LAST + 1) * 3
DATES = ('2026-12-29', '2026-12-30')


def ceiling(limit, day):
    # Separate trial allowance, even if the runner crosses KST midnight.
    return limit - RESERVE if day in DATES and limit > RESERVE + 100 else limit


def check_batch(folder, rows, batch, coverage):
    require(batch.total_count == len(batch.items), 'PAGE_MISMATCH')
    incoming = project(batch.items)
    require(incoming.keys() <= rows.keys(), 'NEW_CHARGER')
    old = {key: rows[key] for key in incoming}
    state = {key: [timestamp(r['statUpdDt']) or '', r['stat'], r['busiId']]
             for key, r in old.items()}
    fixes = {}
    changes = delta(state, incoming, fixes)
    patch = save(folder, 'patch.gz', [changes, fixes])
    decoded = read(folder, patch)
    require(decoded == [changes, fixes], 'REPLAY_FAILED')
    for edits in decoded:
        state.update(edits)
    comparison = compare_reference(folder, dict(statusCoverageAt=coverage, rows=old), [batch], state)
    require(comparison['different'] == 0, 'REFERENCE_MISMATCH')
    for key in changes.keys() | fixes.keys():
        stamp, status, owner = state[key]
        rows[key] = dict(statUpdDt=parse_iso(stamp).astimezone(KST).strftime('%Y%m%d%H%M%S'),
                         stat=status, busiId=owner)
    return dict(compared=len(incoming), different=0, corrections=len(fixes), delta=len(changes))


def summary(samples, anchor):
    starts = [s.get('start') for s in samples]
    gaps = [b-a for a, b in zip(starts, starts[1:]) if a is not None and b is not None]
    bad = [i for i, s in enumerate(samples) if s.get('slot') != i or not s.get('ok')
           or s.get('different') != 0 or s.get('compared') != s.get('rows')
           or s.get('start') is None or abs(s['start']-anchor-i*60) >= 2]
    ties = sum(s.get('corrections', 0) for s in samples)
    broken = sum(abs(g-60) >= 2 for g in gaps)
    return dict(expected=LAST+1, successful=sum(bool(s.get('ok')) for s in samples),
                attempted=sum(t is not None for t in starts), invalid=bad,
                minGap=min(gaps, default=None), maxGap=max(gaps, default=None),
                brokenIntervals=broken, corrections=ties, calls=sum(s['calls'] for s in samples),
                compared=sum(s.get('compared', 0) for s in samples),
                passed=len(samples)==LAST+1 and len(gaps)==LAST and not (bad or broken or ties),
                published=False)


def initial(limit):
    cache = Path('.cache/evchargingstation')
    ledger = json.loads((cache/'budget.json').read_bytes())
    today = utcnow().astimezone(KST).date().isoformat()
    require(today == DATES[0] and limit > RESERVE+100 and ledger['date'] <= today
            and (ledger['date'] < today or 0 <= ledger['calls'] <= ceiling(limit, today)-100),
            'NO_HEADROOM')
    base = json.loads((cache/'state.json').read_bytes())
    require(base['schemaVersion']==1 and base['rows'] and not base.get('needsFullRefresh'), 'BASE_REQUIRED')
    rows = {k: dict(statUpdDt=text(r.get('statUpdDt')), stat=text(r.get('stat')) or '0',
                    busiId=text(r.get('busiId'))) for k,r in base['rows'].items()
            if text(r.get('delYn')).upper() != 'Y'}
    return dict(rows=rows, coverage=base['statusCoverageAt'], generation=base['releaseId'],
                samples=[], sha=os.environ['GITHUB_SHA'], run=os.environ['GITHUB_RUN_ID'])


def sample(ctx, slot, client, folder):
    target = ctx['anchor'] + slot*60
    time.sleep(max(0, target-time.time()))
    tick = time.time()
    result = dict(slot=slot, ok=False, calls=0, kst=datetime.fromtimestamp(tick, KST).date().isoformat())
    if tick-target >= 2:
        return dict(result, error='SLOT_MISSED')
    if result['kst'] not in DATES:
        return dict(result, error='OUTSIDE_BUDGET_DATES')
    try:
        prior = parse_iso(ctx['coverage'])
        age = (utcnow()-prior).total_seconds()
        require(age >= 0, 'CLOCK_REVERSED')
        period = window(age) if age < 600 else 2
        result.update(start=time.time(), period=period)
        batch = client.fetch_all('getChargerStatus', period=period)
        result.update(start=batch.started_at.timestamp(), end=batch.completed_at.timestamp(),
                      rows=len(batch.items), pages=batch.pages)
        require(batch.items, 'EMPTY_NATIONAL_STATUS')
        covered = (batch.completed_at-prior).total_seconds() <= period*60
        # After a gap, still measure the remaining slots but never pass this run.
        prior_stamp = ctx['coverage'] if covered else iso(batch.started_at)
        result.update(check_batch(folder, ctx['rows'], batch, prior_stamp))
        ctx['coverage'] = iso(batch.started_at)
        require(covered, 'STATUS_GAP')
        require(abs(result['start']-target) < 2, 'SLOT_MISSED')
        require(time.time() < target+60, 'SLOT_OVERRUN')
        result['ok'] = True
    except CollectionError as exc:
        result['error'] = exc.code
    result.update(calls=client.budget.used, retries=client.budget.retries)
    return result


def main():
    part = int(os.environ['GITHUB_JOB'][1:])
    require(0 <= part < 5 and os.environ['GITHUB_RUN_ATTEMPT']=='1', 'BAD_PART')
    ROOT.mkdir(exist_ok=True)
    if part == 0:
        ctx = initial(int(os.environ['DAY_LIMIT']))
        ctx['anchor'] = int(time.time())+2
    else:
        ctx = read(ROOT, dict(name='checkpoint.gz', sha256=os.environ['PREVIOUS']))
    first = part*WIDTH
    require(ctx['sha']==os.environ['GITHUB_SHA'] and ctx['run']==os.environ['GITHUB_RUN_ID']
            and len(ctx['samples'])==first, 'BAD_HANDOFF')
    print('EV shadow anchor', ctx['anchor'], ctx['generation'], 'part', part, flush=True)
    with TemporaryDirectory() as tmp:
        for slot in range(first, first+WIDTH+int(part==4)):
            client = OpenDataClient(os.environ['DATA_GO_KR_SERVICE_KEY'], budget=CallBudget(3, 3),
                                    page_size=9999, status_page_size=9999, timeout=18,
                                    retries=2, network_retry_timeout=14)
            item = sample(ctx, slot, client, Path(tmp))
            ctx['samples'].append(item)
            print('EV shadow sample', json.dumps(item), flush=True)
    if part != 4:
        digest = save(ROOT, 'checkpoint.gz', ctx)['sha256']
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            print('digest='+digest, file=out)
    report = summary(ctx['samples'], ctx['anchor'])
    report['kstCalls'] = {day: sum(s['calls'] for s in ctx['samples'] if s['kst']==day) for day in DATES}
    report['handoffGaps'] = [round(ctx['samples'][n]['start'] - ctx['samples'][n-1]['start'], 3)
                              if all('start' in s for s in ctx['samples'][n-1:n+1]) else None
                              for n in range(WIDTH, len(ctx['samples']), WIDTH) if n < LAST]
    print('EV shadow summary', json.dumps(report), flush=True)
    if part==4:
        del ctx['rows']
        Path('minute-day.json').write_text(json.dumps(dict(**ctx, summary=report)))
        return 0 if report['passed'] else 1
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('EV shadow stopped', exc.code if isinstance(exc, CollectionError) else type(exc).__name__)
        sys.exit(1)
