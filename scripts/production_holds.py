"""Recheck inactive disputes with live, station-scoped production reads."""
from collections import Counter, defaultdict
from copy import copy
import json
import time

from scripts.correction_history import base_conflicts
from scripts.hold_check import classify_hold
from server.client import Batch, CollectionError, iso
from server.collector import STATUS_FIELDS, parse_iso, record_key, text


def station_read(client, station, deadline):
    # One complete page or nothing. Only a transport failure can retry.
    # A retry still counts as a single observation for this production cycle.
    reader = copy(client)
    reader.timeout = 7
    reader.retries = 1
    reader.network_retry_timeout = 5
    reader.retry_network_only = True
    reader.request_deadline = deadline
    reader.budget.check_pages(3)  # two attempts plus a spare call
    start = reader.clock()
    page = reader._page('getChargerInfo', 1, dict(statId=station))
    end = reader.clock()
    if page.page_no not in (None, 1) or page.total_count != len(page.items):
        raise CollectionError('INCOMPLETE_PAGE', 'Incomplete station response')
    rows = [dict(r, _observedAt=iso(end)) for r in page.items]
    if len({record_key(r) for r in rows}) != len(rows):
        raise CollectionError('DUPLICATE_INVENTORY', 'Duplicate station identity')
    return Batch(rows, start, end, page.total_count, 1)


def recheck(previous, state, batch, client):
    # Only AFTER the national delta is complete. Never feed a station response
    # into the national coverage clock, the comparison input or the one-minute job.
    history = state.pop('stationChecks', {})
    cooldown = state.pop('stationCooldown', {})
    deferred = {}
    holds = base_conflicts(state['rows'])
    if not holds:
        return {}
    groups = defaultdict(list)
    touched = {record_key(row) for row in batch.items}
    for key, event in holds.items():
        row = state['rows'][key]
        if (key in touched or row.get('_statusRegressed') or not event['operator']
                or event['operator'] != event['inventoryOperator']
                or event['sourceTime'] != event['inventoryTime']
                or event['status'] not in {'1','2','3','4','5','6','9'}
                or record_key(row) != key
                or text(row.get('delYn')).upper() != 'N'
                or previous['rows'].get(key, {}).get('_statusConflict') != row['_statusConflict']):
            continue
        observed = parse_iso(cooldown.get(key))
        if observed and 0 <= (batch.started_at-observed).total_seconds() < 3600:
            deferred[key] = cooldown[key]
            continue
        groups[event['statId']].append(key)
    counts = Counter(held=len(holds), deferred=len(deferred))
    confirmed = {}
    prior = parse_iso(previous['statusCoverageAt'])
    # Bound the cost and leave at least 210 seconds for publishing. Rotate
    # starting stations when more than four are waiting.
    stations = sorted(groups)
    if stations:
        start = previous.get('stationCursor', 0) % len(stations)
        stations = stations[start:] + stations[:start]
        state['stationCursor'] = start
    # Let partially confirmed stations finish, then continue at the cursor.
    stations.sort(key=lambda s: not any(k in history for k in groups[s]))
    deadline = time.time() + 12
    for station in stations[:4]:
        now = client.clock()
        if not prior or not 0 <= (now-prior).total_seconds() < 375 or (now-batch.completed_at).total_seconds() > 12:
            break
        state['stationCursor'] += 1
        try:
            info = station_read(client, station, deadline)
            counts['stations'] += 1
            if info.started_at < batch.completed_at or info.completed_at < info.started_at:
                continue
            for key in groups[station]:
                event = holds[key]
                check = classify_hold(event, info)
                counts[check['result']] += 1
                if check['result'] in ('repeat', 'older', 'reversal'):
                    # Same-source-time repeats are never new evidence, even
                    # across multiple production cycles. Skip hourly duplicates.
                    deferred[key] = check['observedAt']
                    continue
                if (check['result'] != 'newer' or check['sourceTime'] <= event['sourceTime']
                        or check['status'] not in {'1','2','3','4','5','6','9'}):
                    continue
                # Require three fresh matching reads in separate consecutive
                # production batches. Reversals, skips, gaps and read errors reset.
                signature = [event['operator'], event['sourceTime'], event['status'],
                             check['sourceTime'], check['status']]
                last = history.get(key, {})
                seen = parse_iso(last.get('observed'))
                streak = 1
                if (last.get('signature') == signature and seen
                        and last.get('coverage') == previous['statusCoverageAt']
                        and 300 <= (batch.started_at - prior).total_seconds() < 600
                        and 240 <= (info.completed_at - seen).total_seconds() < 600
                        and last.get('count') in (1, 2)):
                    streak += last['count']
                if streak == 3:
                    # Use only the verified newer status and its true source
                    # time. Preserve station metadata and nationwide coverage.
                    fresh = next(r for r in info.items if record_key(r) == key)
                    row = {k:v for k,v in state['rows'][key].items()
                           if k not in STATUS_FIELDS and k != '_statusConflict'}
                    row.update({k:v for k,v in fresh.items() if k in STATUS_FIELDS})
                    state['rows'][key] = row
                    counts['confirmed'] += 1
                else:
                    confirmed[key] = dict(signature=signature, count=streak,
                                          coverage=state['statusCoverageAt'], observed=check['observedAt'])
                    counts['round'+str(streak)] += 1
        except (CollectionError, OSError, ValueError, KeyError, TypeError):
            counts['unavailable'] += 1
            break
    if deferred:
        state['stationCooldown'] = deferred
    if confirmed:
        state['stationChecks'] = confirmed
    counts['remaining'] = len(holds)-counts['confirmed']
    print('EV production station checks', json.dumps(counts), flush=True)
    return dict(counts)
