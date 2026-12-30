"""Audit timestamp ties using only the next three scheduled observations."""
from collections import Counter

from server.client import iso
from server.collector import parse_iso, record_key, text


def observed_in_batch(row):
    start = parse_iso(row.get('requestedAt'))
    page = parse_iso(row.get('pageObservedAt'))
    end = parse_iso(row.get('observedAt'))
    return None not in (start, page, end) and start <= page <= end


def verdict(event):
    checks = event['checks']
    if event.get('reversal') or any(c['result'] == 'conflict' for c in checks):
        return 'conflict'
    if len(checks) < 3:
        return 'pending'
    if (not event['originOK'] or not observed_in_batch(event)
            or [c['slot'] for c in checks] != [event['slot']+i for i in (1, 2, 3)]
            or not event['operator']
            or event['operator'] != event['previousOperator']
            or any(c['result'] != 'confirmed' for c in checks)):
        return 'insufficient'
    return 'consistent_candidate'


class Observation:
    """One slot, including any bridge. Never serialize full batches."""
    def __init__(self, history, slot):
        self.history = history
        self.slot = slot
        self.pending = [e for e in history if 1 <= slot-e['slot'] <= 3]
        self.created = []
        self.evidence = []

    def record(self, batch, previous, incoming, fixes, source):
        at = iso(batch.completed_at)
        keys = {e['statId']+'\x1f'+e['chgerId'] for e in self.pending}
        keys.update(fixes)
        page_times, raw = {}, {}
        if keys:
            for row in batch.items:
                key = record_key(row)
                if key in keys:
                    observed = parse_iso(row.get('_observedAt'))
                    page_times[key] = iso(observed) if observed else None
                    raw[key] = text(row.get('statUpdDt'))
        for key in fixes:
            # The replay patch can inherit an operator from the snapshot.
            # Only the unmerged feed can establish who supplied this change.
            stamp, status, owner = incoming[key]
            station, charger = key.split('\x1f')
            self.created.append(dict(
                slot=self.slot, source=source, statId=station, chgerId=charger,
                previousOperator=previous[key][2], operator=owner,
                before=previous[key][1], after=status, sourceTime=stamp, statUpdDt=raw[key],
                requestedAt=iso(batch.started_at), observedAt=at,
                pageObservedAt=page_times[key], checks=[]))
        # Even an unchanged primary can contradict a later recovery.
        self.evidence.append((source, iso(batch.started_at), at, incoming, page_times))

    def finish(self, sample):
        for e in self.pending + self.created:
            key = e['statId']+'\x1f'+e['chgerId']
            observations = []
            for source, start, at, data, page_times in self.evidence:
                if key not in data:
                    continue
                stamp, status, owner = data[key]
                observations.append(dict(source=source, requestedAt=start, observedAt=at,
                                         pageObservedAt=page_times.get(key),
                                         sourceTime=stamp,
                                         status=status, operator=owner))
            if e['slot'] == self.slot:
                # Two differing values inside one slot are never two confirmations.
                if any(r['sourceTime']==e['sourceTime'] and r['status']!=e['after']
                       for r in observations):
                    e['reversal'] = True
                e['originOK'] = sample['ok']
            else:
                result = classify(e, observations, sample)
                e['checks'].append(dict(slot=self.slot, result=result, start=sample.get('start'),
                                        period=sample.get('period'), error=sample.get('error'),
                                        observations=observations))
            e['verdict'] = verdict(e)
        self.history.extend(self.created)


def classify(event, observations, sample):
    if any(r['sourceTime']==event['sourceTime'] and r['status']!=event['after']
           for r in observations):
        return 'conflict'
    if not sample['ok']:
        return 'failed'
    primary = next((r for r in observations if r['source']=='primary'), None)
    if not primary:
        return 'absent'
    # A bridge can disprove a primary reading, but cannot replace it.
    if not event['operator'] or any(r['operator'] != event['operator'] for r in observations):
        return 'unverified_operator'
    if any(r['sourceTime'] > event['sourceTime'] for r in observations):
        return 'superseded'
    if any(r['sourceTime'] < event['sourceTime'] for r in observations):
        return 'older'
    if not all(observed_in_batch(r) for r in observations):
        return 'unverified_page'
    return 'confirmed'


def counts(history):
    return dict(Counter(e['verdict'] for e in history))
