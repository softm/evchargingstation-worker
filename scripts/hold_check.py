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


def observe_holds(history, client, slot, deadline):
    import time
    from collections import Counter
    groups = {}
    for event in history.values():
        groups.setdefault(event['statId'], []).append(event)
    outcomes = Counter()
    for station, events in sorted(groups.items()):
        if client.budget.used >= client.budget.per_run or time.time()+12 >= deadline:
            outcomes['deferred'] += len(events)
            continue
        info = client.fetch_all('getChargerInfo', statId=station)
        for event in events:
            reading = classify_hold(event, info)
            event.setdefault('stationChecks', []).append(dict(slot=slot, **reading))
            outcomes[reading['result']] += 1
    return dict(outcomes)
