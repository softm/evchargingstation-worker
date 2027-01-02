"""One bounded, read-only 24-hour shadow run. Never publish a trial snapshot."""
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.correction_history import Observation, base_conflicts, base_counts, counts
from server.client import atomic_json
from scripts.cadence import compare_reference, delta, project, read, require, save, window
from server.client import Batch, CallBudget, CollectionError, KST, iso, utcnow
from server.collector import record_key
from scripts.status_recovery import ShadowClient, complete_feed, resolve
from server.collector import parse_iso, text, timestamp

ROOT = Path('.minute-shadow')
LAST = 1440
WIDTH = 288
SLOT_LIMIT = 6
# Preserve earlier KST reservations and the conservative headroom check.
# Maximum per minute: original 3, recovery 6, correction audit 6.
RESERVE = (LAST + 1) * (3 + 6 + SLOT_LIMIT)
DATES = ('2027-01-02', '2027-01-03')
START_HOUR, STOP_HOUR = 20, 23
PRIOR_PROBE_CALLS = 21 + 17  # Jan 2 audits 53224922118 and 53225739126, p0 only.
JAN_1_RESERVED = 8310  # Do not raise the live collection ceiling mid-day.
PROBE_SLOTS = 5
ROTATIONS = 6
SEGMENTS = 6 + ROTATIONS

def in_start_window(local):
    return local.date().isoformat() == DATES[0] and START_HOUR <= local.hour < STOP_HOUR


def allowance(day):
    if day in ('2026-12-29', '2026-12-30'):
        return RESERVE
    if day == '2026-12-31':
        return 2*(LAST+1)*SLOT_LIMIT
    if day == '2027-01-01':
        return JAN_1_RESERVED
    # Only one probe can make requests. Count it separately from s0.
    if day == DATES[0]:
        remaining = (PROBE_SLOTS + LAST - 60*START_HOUR) * SLOT_LIMIT
        return max(5451, PRIOR_PROBE_CALLS + remaining)
    if day == DATES[1]:
        # Include the closing sample and an attempt crossing midnight.
        return (60*STOP_HOUR + 2) * SLOT_LIMIT
    return 0


def ceiling(limit, day):
    # Separate trial allowance, even if the runner crosses KST midnight.
    reserve = allowance(day)
    return limit - reserve if limit > reserve + 100 else limit


def check_batch(folder, rows, batch, coverage, audit=None, source='primary', *, additions=()):
    require(batch.total_count == len(batch.items), 'PAGE_MISMATCH')
    incoming = project(batch.items)
    require(incoming.keys() <= rows.keys(), 'NEW_CHARGER')
    old = {key: rows[key] for key in incoming}
    state = {key: [timestamp(r['statUpdDt']) or '', r['stat'], r['busiId']]
             for key, r in old.items()}
    before = state.copy()
    # Both mergers ignore older values. Agreement alone cannot establish
    # monotonic input. Inventory looked up after this feed is not a prior read.
    regressions = sum(value[0] < before[key][0] for key, value in incoming.items()
                      if key not in additions)
    # The group reader keeps the prior code when an undated observation
    # postdates a different incoming code. Both raw mergers can still agree.
    # Keep their actual result, but never certify that ambiguous transition.
    undated = 0
    for key, (stamp, status, _) in incoming.items():
        if before[key][0] or status == before[key][1] or key in additions:
            continue
        observed = parse_iso(old[key].get('_observedAt'))
        if observed is None or stamp < iso(observed):
            undated += 1
    fixes = {}
    changes = delta(state, incoming, fixes)
    patch = save(folder, 'patch.gz', [changes, fixes])
    decoded = read(folder, patch)
    require(decoded == [changes, fixes], 'REPLAY_FAILED')
    for edits in decoded:
        state.update(edits)
    comparison = compare_reference(folder, dict(statusCoverageAt=coverage, rows=old), [batch], state)
    require(comparison['different'] == 0, 'REFERENCE_MISMATCH')
    if audit is not None:
        audit.record(batch, before, incoming, fixes, source)
    for key in changes.keys() | fixes.keys():
        stamp, status, owner = state[key]
        rows[key] = dict(statUpdDt=parse_iso(stamp).astimezone(KST).strftime('%Y%m%d%H%M%S'),
                         stat=status, busiId=owner)
    return dict(compared=len(incoming), different=0, corrections=len(fixes), delta=len(changes),
                sourceRegressions=regressions, undatedConflicts=undated)


def summary(samples, anchor, breaks=()):
    starts = [s.get('start') for s in samples]
    gaps = [b-a for a, b in zip(starts, starts[1:]) if a is not None and b is not None]
    successful = [s['start'] for s in samples if s.get('ok') and s.get('start') is not None]
    success_gaps = [b-a for a, b in zip(successful, successful[1:])]
    # Re-reading a whole feed is distinct from a transport retry. Both HTTP
    # traces can be clean even when the first feed failed integrity checks.
    discarded = {source: Counter() for source in ('primary', 'recovery')}
    regressions = dict.fromkeys(discarded, 0)
    undated = dict.fromkeys(discarded, 0)
    unsafe_slots = set()
    for i, s in enumerate(samples):
        for source, metrics in (('primary', s), ('recovery', s.get('recovery', {}))):
            discarded[source].update(metrics.get('discarded', []))
            checked = metrics.get('partial', metrics)
            for field, totals in (('sourceRegressions', regressions), ('undatedConflicts', undated)):
                count = checked.get(field, 0)
                if count:
                    totals[source] += count
                    unsafe_slots.add(i)
    bad = [i for i, s in enumerate(samples) if s.get('slot') != i or not s.get('ok')
           or i in unsafe_slots
           or s.get('discarded') or s.get('recovery', {}).get('discarded')
           or s.get('different') != 0 or s.get('compared') != s.get('rows')
           or s.get('start') is None or abs(s['start']-anchor-i*60) >= 2]
    # Complete bridges already contribute to the top-level count.
    # Failed subsets still create real audit events, never valid minutes.
    partial_ties = sum(metrics.get('partial', {}).get('corrections', 0)
                       for s in samples for metrics in (s, s.get('recovery', {})))
    ties = sum(s.get('corrections', 0) for s in samples) + partial_ties
    broken = sum(abs(g-60) >= 2 for g in gaps)
    return dict(expected=LAST+1, successful=sum(bool(s.get('ok')) for s in samples),
                attempted=sum(t is not None for t in starts), invalid=bad,
                minGap=min(gaps, default=None), maxGap=max(gaps, default=None),
                maxSuccessGap=max(success_gaps, default=None),
                brokenIntervals=broken, corrections=ties, partialCorrections=partial_ties,
                calls=sum(s['calls'] for s in samples),
                compared=sum(s.get('compared', 0) for s in samples),
                discardedInputs=discarded, sourceRegressions=regressions,
                undatedConflicts=undated, coverageBreaks=len(breaks),
                passed=len(samples)==LAST+1 and len(gaps)==LAST and not (bad or broken or ties or breaks),
                published=False)


def request_summary(samples, anchor, handoffs):
    """Audit client dispatch and body completion independently of scheduler ticks."""
    daily = dict.fromkeys(DATES, 0)
    starts, bad = [], []
    errors = 0
    for i, item in enumerate(samples):
        trace = item.get('requests', [])
        start = trace[0]['start'] if trace else None
        starts.append(start)
        target = anchor + 60*i
        valid = (start is not None and len(trace) == item['calls'] and
                 trace[0]['operation'] == 'getChargerStatus' and trace[0]['page'] == 1 and
                 trace[0]['attempt'] == 1 and abs(start-target) < 2)
        last = start
        for row in trace:
            at = row['start']
            day = datetime.fromtimestamp(at, KST).date().isoformat()
            daily[day] = daily.get(day, 0) + 1
            errors += int('kind' in row)
            valid = (valid and day in DATES and 'kind' not in row and 'response' in row
                     and last <= at <= row['response'] <= row['finish'] < target+60)
            last = row['finish']
        if not valid:
            bad.append(i)
    gaps = [b-a if a is not None and b is not None else None for a,b in zip(starts,starts[1:])]
    broken = sum(g is None or abs(g-60) >= 2 for g in gaps)
    return dict(kstCalls=daily, requestErrors=errors, invalidRequests=bad,
                brokenRequestIntervals=broken, requestTimingOK=not (bad or broken),
                maxRequestGap=max((g for g in gaps if g is not None), default=None),
                requestHandoffGaps=[gaps[h['next']-1] for h in handoffs if h['next'] < len(samples)])


def check_start(coverage, anchor):
    prior = parse_iso(coverage)
    require(prior is not None and 0 <= anchor-prior.timestamp() <= 240, 'STALE_BASE')


def check_baseline(base, manifest, anchor, *, diagnostic=False):
    """Only a fresh, internally consistent production checkpoint can open a trial."""
    check_start(base.get('statusCoverageAt'), anchor)
    generation = base.get('releaseId')
    rows = base.get('rows')
    require(generation and rows and not base.get('needsFullRefresh')
            and manifest.get('mode') == 'snapshot'
            and manifest.get('freshnessThresholdSeconds') == 600
            and manifest.get('statusCoverageAt') == base['statusCoverageAt']
            and manifest.get('totalChargers') == len(rows)
            and manifest.get('regions') and all(
                r.get('path', '').startswith(f'releases/{generation}/regions/')
                for r in manifest['regions']), 'INCONSISTENT_BASE')
    conflicts = sum(bool(r.get('_statusConflict')) for r in rows.values())
    require(manifest.get('statusConflicts', 0) == conflicts, 'INCONSISTENT_BASE')
    # The requested five observations can diagnose holds. short_pass still
    # rejects every such run, and s0 must independently have a clean base.
    require(not manifest.get('statusRegressions') and (diagnostic or not conflicts)
            and not any(r.get('_statusRegressed') for r in rows.values()), 'UNRESOLVED_BASE')


def checkpoint_row(row):
    stamp = text(row.get('statUpdDt'))
    result = dict(statUpdDt=stamp, stat=text(row.get('stat')) or '0', busiId=text(row.get('busiId')))
    if not stamp:
        result['_observedAt'] = row.get('_observedAt')
    return result


def initial(limit):
    cache = Path('.cache/evchargingstation')
    ledger = json.loads((cache/'budget.json').read_bytes())
    local = utcnow().astimezone(KST)
    today = local.date().isoformat()
    require(in_start_window(local) and limit > RESERVE+100 and ledger['date'] <= today
            and (ledger['date'] < today or 0 <= ledger['calls'] <= ceiling(limit, today)-100),
            'NO_HEADROOM')
    base = json.loads((cache/'state.json').read_bytes())
    require(base['schemaVersion']==1 and base['rows'] and not base.get('needsFullRefresh'), 'BASE_REQUIRED')
    check_baseline(base, json.loads(Path('public/data/manifest.json').read_bytes()), int(time.time())+3,
                   diagnostic=os.environ.get('GITHUB_JOB') in ('p0','p1','p2'))
    rows = {k: checkpoint_row(r) for k,r in base['rows'].items()
            if text(r.get('delYn')).upper() != 'Y'}
    disputed = base_conflicts(base['rows'])
    return dict(freshStart=True, rows=rows, coverage=base['statusCoverageAt'], generation=base['releaseId'],
                baseRegressions=sum(1 for r in base['rows'].values() if r.get('_statusRegressed')),
                baseConflicts=len(disputed), baseConflictHistory=disputed,
                samples=[], sha=os.environ['GITHUB_SHA'], run=os.environ['GITHUB_RUN_ID'])


def inventory_failure(ctx, batch, metrics, source, error, evidence):
    # Resolution is atomic. A batch error does not imply every new charger
    # has a malformed record. Keep all uncommitted IDs out of public logs.
    history = ctx.setdefault('inventoryHistory', [])
    for row in batch.items:
        key = record_key(row)
        if key not in ctx['rows']:
            history.append(dict(slot=len(ctx.get('samples', [])), source=source,
                                statId=text(row['statId']), chgerId=text(row['chgerId']),
                                operator=text(row.get('busiId')), status=text(row['stat']),
                                sourceTime=timestamp(row['statUpdDt']), observedAt=iso(batch.completed_at),
                                batchError=error, batchIssue=metrics.get('inventoryIssue'),
                                inventory=evidence.get(key)))


def inventory_followup(ctx, batch, additions, source):
    # Only a later, independently validated station lookup plus a successful
    # comparison can establish the identity. Never backfill a failed minute.
    if not additions or not ctx.get('inventoryHistory'):
        return
    incoming = project(batch.items)
    for event in ctx['inventoryHistory']:
        key = record_key(event)
        if 'followup' in event or key not in additions:
            continue
        stamp, status, operator = incoming[key]
        if not operator or event['operator'] != operator or stamp < event['sourceTime']:
            continue
        if stamp == event['sourceTime'] and status != event['status']:
            continue
        event['followup'] = dict(slot=len(ctx.get('samples', [])), source=source,
                                 observedAt=iso(batch.completed_at), sourceTime=stamp, status=status,
                                 inventoryTime=timestamp(additions[key]['statUpdDt']),
                                 inventoryStatus=additions[key]['stat'])


def ingest(ctx, client, batch, folder, deadline, metrics, prior, audit=None, source='primary'):
    rows = ctx['rows']
    evidence = {}
    try:
        additions = resolve(client, rows, batch, deadline, metrics, evidence)
    except CollectionError as exc:
        # Check the known subset, but never certify this minute or move the
        # complete checkpoint when even one identity remains unresolved.
        known = [r for r in batch.items if record_key(r) in rows]
        metrics['unresolved'] = len(batch.items)-len(known)
        metrics['inventoryChecked'] = len(evidence)
        metrics['inventoryInvalid'] = sum('issue' in detail for detail in evidence.values())
        inventory_failure(ctx, batch, metrics, source, exc.code, evidence)
        if known:
            partial = Batch(known, batch.started_at, batch.completed_at, len(known), batch.pages)
            # Replay only against a scratch subset. A rejected feed must
            # not change the next comparison or the runner checkpoint.
            subset = {k: rows[k] for k in map(record_key, known)}
            metrics['partial'] = check_batch(folder, subset, partial, prior, audit, source)
        raise
    staged = {k: rows[k] for k in map(record_key, batch.items) if k in rows}
    staged.update(additions)
    metrics.update(check_batch(folder, staged, batch, prior, audit, source, additions=additions))
    if metrics.get('reason') in ('MOVING_TOTAL', 'INVALID_STATUS', 'NETWORK_ERROR'):
        require(time.time() < deadline, 'SLOT_OVERRUN')
    inventory_followup(ctx, batch, additions, source)
    rows.update(staged)


def observation_period(audit, now):
    # A tie at the edge of the two-minute feed would otherwise age out
    # before even the first follow-up. Use one common national input for
    # both mergers. Never issue a separate poll or infer an absent value.
    period = 2
    if audit is None:
        return period
    for event in audit.pending:
        stamp = parse_iso(event['sourceTime'])
        if stamp is not None:
            age = (now-stamp).total_seconds()
            if 0 <= age < 600:
                period = max(period, window(age))
    return period


def recover_extended_audit(ctx, client, folder, deadline, result, audit, prior,
                           reason, rejected=None):
    # Never patch an incomplete extended input. A fresh national read can
    # protect the next checkpoint, but cannot certify the failed observation.
    now = utcnow()
    if time.time()+12 >= deadline or not 0 <= (now-prior).total_seconds() < 120:
        return
    if rejected is not None:
        original = project(rejected.items)
        unknown = original.keys() - ctx['rows'].keys()
        if not unknown or any((now-parse_iso(original[k][0])).total_seconds() <= 120
                              for k in unknown):
            result['recoveryBlocked'] = 'UNRESOLVED_CHARGER'
            return
    try:
        client.budget.check_pages(1)
    except CollectionError as exc:
        result['recoveryBlocked'] = exc.code
        return
    recovery = result['recovery'] = dict(period=2, reason=reason)
    try:
        batch = complete_feed(client, 2, deadline, recovery)
        recovery.update(rows=len(batch.items), pages=batch.pages,
                        start=batch.started_at.timestamp(), end=batch.completed_at.timestamp())
        require(prior < batch.started_at <= batch.completed_at, 'CLOCK_REVERSED')
        require((batch.completed_at-prior).total_seconds() <= 120, 'STATUS_GAP')
        require(time.time() < deadline, 'SLOT_OVERRUN')
        if rejected is not None:
            require(batch.started_at >= rejected.completed_at, 'CLOCK_REVERSED')
            incoming = project(batch.items)
            # No second inventory lookup or silent loss of a recent change.
            recovery['unknown'] = len(incoming.keys() - ctx['rows'].keys())
            require(not recovery['unknown'], 'UNRESOLVED_CHARGER')
            for key, (stamp, status, owner) in original.items():
                if stamp >= ctx['coverage']:
                    require(key in incoming, 'STATUS_GAP')
                    updated, code, operator = incoming[key]
                    require(operator and operator == owner, 'ID_COLLISION')
                    require(updated > stamp or (updated == stamp and code == status),
                            'STATUS_MISMATCH')
        ingest(ctx, client, batch, folder, deadline, recovery, ctx['coverage'], audit, 'recovery')
        result['corrections'] = recovery['corrections']
        ctx['coverage'] = iso(batch.started_at)
    except CollectionError as exc:
        recovery['error'] = exc.code


def exhausted_page_reset(result, period):
    pair = result.get('requests', [])[-2:]
    return (len(pair) == 2 and pair[0].get('page', 0) > 1
            and all(row.get('operation') == 'getChargerStatus'
                    and row.get('period') == period and row.get('page') == pair[0]['page']
                    and row.get('attempt') == n and row.get('kind') == 'reset'
                    and row.get('stage') == 'headers' for n, row in enumerate(pair, 1)))


def collect_slot(ctx, client, folder, deadline, result, audit=None):
    prior = parse_iso(ctx['coverage'])
    now = utcnow()
    require(prior and now >= prior, 'CLOCK_REVERSED')
    # Only initial synchronization may use one complete national feed
    # instead of a primary + a later multi-page bridge. Never infer
    # coverage from a tie follow-up or an incomplete response.
    bootstrap = ctx.get('freshStart') and result.get('slot') == 0 and ctx.get('samples') == [] and not getattr(audit, 'pending', ())
    period = window((now-prior).total_seconds()) if bootstrap else observation_period(audit, now)
    if ctx.get('freshStart') and not bootstrap:
        # Keep nationwide input independent of aging individual corrections.
        period = 2
    result.update(start=time.time(), period=period)
    try:
        batch = complete_feed(client, period, deadline, result)
    except CollectionError as exc:
        if period > 2 and exc.code == 'MOVING_TOTAL' and result.get('discarded') == ['MOVING_TOTAL']:
            result['discarded'].append(exc.code)
            recover_extended_audit(ctx, client, folder, deadline, result, audit, prior, exc.code)
        elif period > 2 and exc.code == 'NETWORK_ERROR' and exhausted_page_reset(result, period):
            # The expanded feed never completed. Keep the original exception,
            # discarded reads and both attempts even when the short feed works.
            recover_extended_audit(ctx, client, folder, deadline, result, audit, prior, exc.code)
        raise
    result.update(batchStart=batch.started_at.timestamp(), end=batch.completed_at.timestamp(),
                  rows=len(batch.items), pages=batch.pages)
    # An extended audit window never certifies a gap in collection.
    covered = (batch.completed_at-prior).total_seconds() <= (period*60 if bootstrap else 120)
    if bootstrap:
        require(prior <= batch.started_at <= batch.completed_at, 'CLOCK_REVERSED')
        require(covered, 'STATUS_GAP')
    # Verify the mandatory national input before a moving multi-page bridge
    # can consume the slot budget. Partial validation never moves coverage.
    try:
        ingest(ctx, client, batch, folder, deadline, result,
               ctx['coverage'] if covered else iso(batch.started_at), audit)
    except CollectionError as exc:
        if (covered and period > 2 and result.get('unresolved')
                and (exc.code == 'NETWORK_ERROR' or
                     (exc.code == 'INVALID_STATUS' and result.get('inventoryIssue')))):
            recover_extended_audit(ctx, client, folder, deadline, result, audit, prior,
                                   exc.code, batch)
        raise
    if covered:
        ctx['coverage'] = iso(batch.started_at)
        return

    recovery = result['recovery'] = {}
    try:
        age = (utcnow()-prior).total_seconds()
        require(age < 600, 'STATUS_GAP')
        period = recovery['period'] = window(age)
        bridge = complete_feed(client, period, deadline, recovery)
        recovery.update(rows=len(bridge.items), pages=bridge.pages,
                        start=bridge.started_at.timestamp(), end=bridge.completed_at.timestamp())
        require((bridge.completed_at-prior).total_seconds() <= period*60, 'STATUS_GAP')
    except CollectionError as exc:
        recovery['error'] = exc.code
        # Preserve the broken interval even though the primary input succeeded.
        ctx.setdefault('breaks', []).append([ctx['coverage'], iso(batch.started_at)])
        ctx['coverage'] = iso(batch.started_at)
        raise
    try:
        ingest(ctx, client, bridge, folder, deadline, recovery, ctx['coverage'], audit, 'recovery')
    except CollectionError as exc:
        # Keep the prior checkpoint for an unresolved bridge, as before.
        recovery['error'] = exc.code
        raise
    result['corrections'] += recovery['corrections']
    ctx['coverage'] = iso(bridge.started_at)


def station_followup(client, audit, deadline, result):
    # Same status endpoint, same arrival order. Never use these narrow reads
    # to advance national coverage or fill a missing national minute.
    seen = {key for source, _, _, data, _ in audit.evidence if source == 'primary'
            for key in data}
    stations = {e['statId'] for e in audit.pending if record_key(e) not in seen}
    for station in sorted(stations):
        require(time.time()+12 < deadline, 'SLOT_OVERRUN')
        batch = client.fetch_all('getChargerStatus', statId=station, period=10)
        require(batch.total_count == len(batch.items) and batch.pages == 1, 'PAGE_MISMATCH')
        require(all(text(r.get('statId')) == station for r in batch.items), 'STATION_SCOPE')
        incoming = project(batch.items)
        wanted = {record_key(e) for e in audit.pending if e['statId'] == station}
        filtered = {k:v for k,v in incoming.items() if k in wanted}
        audit.record(batch, {}, filtered, {}, 'station')
        result['stationFollowups'] = result.get('stationFollowups', 0) + 1


def sample(ctx, slot, client, folder, audit=None):
    target = ctx['anchor'] + slot*60
    time.sleep(max(0, target-time.time()))
    tick = time.time()
    result = dict(slot=slot, ok=False, calls=0, kst=datetime.fromtimestamp(tick, KST).date().isoformat())
    if tick-target >= 2:
        return dict(result, error='SLOT_MISSED')
    if result['kst'] not in DATES:
        return dict(result, error='OUTSIDE_BUDGET_DATES')
    client.request_deadline = target+60
    client.request_trace = result['requests'] = []
    try:
        collect_slot(ctx, client, folder, target+60, result, audit)
        if ctx.get('freshStart') and audit and audit.pending:
            station_followup(client, audit, target+60, result)
        if (slot < PROBE_SLOTS and ctx.get('baseConflictHistory')
                and os.environ.get('GITHUB_JOB') in ('p0', 'p1', 'p2')):
            from scripts.hold_check import observe_holds
            results = observe_holds(ctx['baseConflictHistory'], client, slot, target+60,
                                    remaining_slots=PROBE_SLOTS-slot)
            result['holdChecks'] = results
            print('EV held inventory observation', slot, json.dumps(results), flush=True)
        require(abs(result['start']-target) < 2, 'SLOT_MISSED')
        require(time.time() < target+60, 'SLOT_OVERRUN')
        result['ok'] = True
    except CollectionError as exc:
        result['error'] = exc.code
    result.update(calls=client.budget.used, retries=client.budget.retries)
    if (result.get('error') == 'NETWORK_ERROR' and result['calls'] == 2
            and client.connect_timeouts == [1, 2]):
        result['connectExhausted'] = True
    return result


def log_sample(item):
    raw = json.dumps(item)
    print('EV shadow sample', raw, flush=True)
    if len(raw) > 950:
        # The live Actions view can truncate the tail of a long HTTP trace.
        fields = ('period', 'reason', 'error', 'discarded', 'rows', 'compared', 'different',
                  'corrections', 'unresolved', 'inventoryIssue', 'inventoryInvalid',
                  'sourceRegressions', 'undatedConflicts')
        def compact(metrics):
            data = {k: metrics[k] for k in fields if k in metrics}
            if 'partial' in metrics:
                data['partial'] = {k: metrics['partial'][k] for k in fields if k in metrics['partial']}
            return data
        for source in ('primary', 'recovery'):
            if source == 'recovery' and source not in item:
                continue
            detail = dict(slot=item['slot'], ok=item['ok'], calls=item['calls'],
                          retries=item.get('retries'), source=source,
                          blocked=item.get('recoveryBlocked'),
                          **compact(item if source == 'primary' else item[source]))
            print('EV shadow detail', json.dumps(detail, separators=(',', ':')), flush=True)


def short_pass(report):
    return (report['attempted'] == report['successful'] == 5
            and not any(report[k] for k in (
                'invalid', 'coverageBreaks', 'brokenIntervals', 'corrections',
                'baseConflicts', 'baseRegressions', 'unverifiedInventoryEvents',
                'requestErrors')) and report['requestTimingOK'])


def main():
    probe = os.environ['GITHUB_JOB'] in ('p0', 'p1', 'p2')
    part = 0 if probe else int(os.environ['GITHUB_JOB'][1:])
    require(0 <= part < SEGMENTS and os.environ['GITHUB_RUN_ATTEMPT']=='1', 'BAD_PART')
    ROOT.mkdir(exist_ok=True)
    if part == 0:
        ctx = initial(int(os.environ['DAY_LIMIT']))
        ctx['anchor'] = int(time.time()) + 3
        require(in_start_window(datetime.fromtimestamp(ctx['anchor'], KST)), 'OUTSIDE_START_WINDOW')
        check_start(ctx['coverage'], ctx['anchor'])
    else:
        ctx = read(ROOT, dict(name='checkpoint.gz', sha256=os.environ['PREVIOUS']))
    first = len(ctx['samples'])
    handoffs = ctx.setdefault('handoffs', [])
    stop = PROBE_SLOTS if first < PROBE_SLOTS else min((first//WIDTH + 1)*WIDTH, LAST)
    if stop == LAST:
        stop += 1
    streak = 0
    probe_pending = part > 0
    require(ctx['sha']==os.environ['GITHUB_SHA'] and ctx['run']==os.environ['GITHUB_RUN_ID']
            and len(handoffs)==part and first < LAST+1
            and (not part or handoffs[-1]['next']==first)
            and all(s['slot']==i for i,s in enumerate(ctx['samples'])), 'BAD_HANDOFF')
    print('EV shadow anchor', ctx['anchor'], ctx['generation'], 'part', part, flush=True)
    with TemporaryDirectory() as tmp:
        for slot in range(first, stop):
            client = ShadowClient(os.environ['DATA_GO_KR_SERVICE_KEY'], budget=CallBudget(SLOT_LIMIT, SLOT_LIMIT),
                                    page_size=9999, status_page_size=9999, timeout=12,
                                    retries=1, network_retry_timeout=10)
            history = ctx.setdefault('correctionHistory', [])
            audit = Observation(history, slot, ctx.get('baseConflictHistory'))
            item = sample(ctx, slot, client, Path(tmp), audit)
            audit.finish(item)
            if audit.pending:
                print('EV correction checks', slot, json.dumps(audit.check_counts()), flush=True)
            if audit.created or audit.pending:
                # Permit live inspection without disclosing individual IDs in logs.
                print('EV correction counts', slot, json.dumps(counts(history)), flush=True)
            if audit.created or audit.pending or slot == first:
                atomic_json(Path('minute-corrections.json'), dict(
                    schema=1, run=ctx['run'], sha=ctx['sha'], generation=ctx['generation'],
                    lastAuditSlot=slot, counts=counts(history), events=history))
            ctx['samples'].append(item)
            log_sample(item)
            streak = streak+1 if item.get('error')=='NETWORK_ERROR' else 0
            # Keep the original three-minute threshold on a working runner.
            # A scheduled handoff also changes runners. If the new runner
            # cannot connect on either attempt, save the remaining window
            # for recovery. Never retry this slot or clear the failure.
            # A late handoff may record missed slots without sending a
            # request. Keep those failures, then test the first real attempt.
            failed_probe = probe_pending and streak == 1 and item.get('connectExhausted')
            if item['calls'] or item.get('error') != 'SLOT_MISSED':
                probe_pending = False
            if (streak == 3 or failed_probe) and slot+1 < stop:
                if sum(h['cause']=='network' for h in handoffs) < ROTATIONS:
                    break
                print('EV shadow rotation budget exhausted', slot, flush=True)
    cursor = len(ctx['samples'])
    if cursor <= LAST and not probe:
        require(part+1 < SEGMENTS, 'NO_SEGMENTS')
        handoffs.append(dict(next=cursor, cause='network' if cursor < stop else 'scheduled'))
        print('EV shadow handoff', json.dumps(handoffs[-1]), flush=True)
        digest = save(ROOT, 'checkpoint.gz', ctx)['sha256']
        with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
            print('digest='+digest, file=out)
    report = summary(ctx['samples'], ctx['anchor'], ctx.get('breaks', ()))
    report['auditCounts'] = counts(ctx['correctionHistory'])
    inventory = ctx.get('inventoryHistory', [])
    report['unverifiedInventoryEvents'] = len(inventory)
    report['withoutInventoryFollowup'] = sum('followup' not in e for e in inventory)
    report['baseRegressions'] = ctx.get('baseRegressions', 0)
    report['baseConflicts'] = ctx.get('baseConflicts', 0)
    report['baseConflictEvidence'] = base_counts(ctx.get('baseConflictHistory', {}))
    if ctx['correctionHistory'] or inventory or report['baseRegressions'] or report['baseConflicts']:
        report['passed'] = False
    report.update(request_summary(ctx['samples'], ctx['anchor'], handoffs))
    if not report['requestTimingOK']:
        report['passed'] = False
    report['handoffGaps'] = [round(ctx['samples'][n]['start'] - ctx['samples'][n-1]['start'], 3)
                              if all('start' in s for s in ctx['samples'][n-1:n+1]) else None
                              for n in (h['next'] for h in handoffs) if n < cursor]
    if probe:
        from scripts.hold_check import hold_summary
        report['stationEvidence'] = hold_summary(ctx.get('baseConflictHistory', {}), ctx['samples'])
        report.update(stage='probe', expected=5, shortPassed=short_pass(report))
        if report['baseConflicts']:
            print('EV day blocked by preexisting conflicts', report['baseConflicts'], flush=True)
    print('EV shadow summary', json.dumps(report), flush=True)
    if cursor == LAST+1 or probe:
        del ctx['rows']
        Path('minute-day.json').write_text(json.dumps(dict(**ctx, summary=report)))
        return 0 if report.get('shortPassed', report['passed']) else 1
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        print('EV shadow stopped', exc.code if isinstance(exc, CollectionError) else type(exc).__name__)
        sys.exit(1)
