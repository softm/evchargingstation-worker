"""Read-only follow-up for held identities absent from the national delta."""
from server.collector import flag, record_key, text, timestamp, parse_iso
from server.client import iso


def classify_hold(event, batch):
    key = record_key(event)
    if (batch.pages != 1 or batch.total_count != len(batch.items)
            or any(text(r.get('statId')) != event['statId'] for r in batch.items)):
        return {'result': 'incomplete'}
    found = [r for r in batch.items if record_key(r) == key]
    if len(found) != 1:
        return {'result': 'absent' if not found else 'duplicate'}
    row = found[0]
    stamp = timestamp(row.get('statUpdDt'))
    seen = parse_iso(row.get('_observedAt'))
    status = text(row.get('stat'))
    if (flag(row.get('delYn')) is not False or not stamp or not seen
            or not iso(batch.started_at) <= iso(seen) <= iso(batch.completed_at) or stamp > iso(seen)
            or not event['operator'] or event['operator'] != event['inventoryOperator']
            or text(row.get('busiId')) != event['operator'] or not status):
        return {'result': 'unverified'}
    if stamp > event['sourceTime']:
        result = 'newer'
    elif stamp < event['sourceTime']:
        result = 'older'
    elif event['inventoryTime'] != stamp:
        result = 'unknown_prior'
    else:
        result = 'repeat' if status == event['status'] else 'reversal'
    return dict(result=result, sourceTime=stamp, status=status, observedAt=iso(seen))


def observe_holds(history, client, slot, deadline, *, remaining_slots=1):
    from math import ceil
    import time
    from collections import Counter
    groups = {}
    for event in history.values():
        checks = event.get('stationChecks', [])
        if len(checks) < 3 and all(c['slot'] != slot for c in checks):
            groups.setdefault(event['statId'], []).append(event)
    outcomes = Counter()
    # A large station or a spent slot must not starve the tail every minute.
    def priority(item):
        station, events = item
        return min(len(e.get('stationChecks', [])) for e in events), station

    # Spread the remaining station reads over the probe, retaining enough
    # capacity for a header reset and retry inside this same minute.
    pending = sum(3-priority(item)[0] for item in groups.items())
    quota = ceil(pending / remaining_slots)
    for index, (station, events) in enumerate(sorted(groups.items(), key=priority)):
        if (index >= quota or client.budget.used + 1 + client.retries > client.budget.per_run
                or time.time() + 12*(1+client.retries) >= deadline):
            outcomes['deferred'] += len(events)
            continue
        info = client.fetch_all('getChargerInfo', statId=station)
        for event in events:
            reading = classify_hold(event, info)
            event.setdefault('stationChecks', []).append(dict(slot=slot, **reading))
            outcomes[reading['result']] += 1
    return dict(outcomes)


def hold_summary(history, samples):
    """Account for every held identity. Diagnostics never authorize release."""
    from collections import Counter
    from scripts.correction_history import input_issues
    by_slot = {s['slot']: s for s in samples}
    counts = Counter()
    for event in history.values():
        checks = event.get('stationChecks', [])
        slots = [r['slot'] for r in checks]
        if any(r['result'] == 'reversal' for r in checks):
            outcome = 'reversal'
        elif (len(checks) != 3 or slots != sorted(set(slots)) or
              any(i not in by_slot or not by_slot[i]['ok'] or input_issues(by_slot[i])
                  for i in slots)):
            outcome = 'incomplete'
        elif all(r['result'] == 'repeat' for r in checks):
            outcome = 'unchanged'
        elif (all(r['result'] == 'newer' for r in checks)
              and len({(r['sourceTime'], r['status']) for r in checks}) == 1):
            outcome = 'newerConsistent'
        else:
            outcome = 'unconfirmed'
        counts[outcome] += 1
    return dict(counts)
