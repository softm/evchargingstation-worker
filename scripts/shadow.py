"""Capture only the status fields of a successful batch on the ephemeral runner."""
import json
from pathlib import Path
from server.client import atomic_json,iso
from server.collector import Collector,record_key,text,timestamp

def comparison(old, updated, batch):
    keys = {record_key(row) for row in batch.items}
    def project(state,key):
        row=state['rows'][key]
        return [text(row.get('statId')),text(row.get('chgerId')),text(row.get('stat')) or '0',
                timestamp(row.get('statUpdDt')),row.get('_observedAt')]
    return {
        'coverage':iso(batch.started_at),'completed':iso(batch.completed_at),
        'before':[project(old,k) for k in keys],
        'expected':[project(updated,k) for k in keys],
        'input':[dict({k:text(row.get(k)) for k in ('statId','chgerId','stat','statUpdDt','busiId')},
                      observedAt=row.get('_observedAt'))
                 for row in batch.items]
    }

def conflict_counts(old, updated, batch):
    """Reconcile holds across one delta only. Never expose identities or values."""
    prior = {k: r['_statusConflict'] for k, r in old['rows'].items() if r.get('_statusConflict')}
    incoming = {record_key(row) for row in batch.items}
    # Only incoming keys can acquire a new hold in Collector._delta.
    counts = dict(before=len(prior), added=0, cleared=0, renewed=0, absent=0, observed=0)
    for key in prior.keys() | incoming:
        hold = updated['rows'][key].get('_statusConflict')
        if key not in prior:
            counts['added'] += int(bool(hold))
        elif not hold:
            counts['cleared'] += 1
        elif hold != prior[key]:
            counts['renewed'] += 1
        elif key in incoming:
            counts['observed'] += 1
        else:
            counts['absent'] += 1
    counts['after'] = counts['before'] - counts['cleared'] + counts['added']
    return counts


class ComparisonCollector(Collector):
    def _scheduled_delta(self, previous, requested):
        state, batch = super()._scheduled_delta(previous, requested)
        if requested == 'auto' and self.adaptive_period and self.mode == 'snapshot':
            from scripts.production_holds import recheck
            recheck(previous, state, batch, self.client)
        return state, batch

    def _delta(self, old):
        state,batch=super()._delta(old)
        try:
            atomic_json(Path('.cache/ev-comparison-input.json'),comparison(old,state,batch))
        except (OSError,ValueError,TypeError,KeyError):
            # Never make the current public collector depend on the trial reader.
            pass
        try:
            counts = conflict_counts(old, state, batch)
            if counts['before'] or counts['after']:
                print('EV delta conflict counts', json.dumps(counts), flush=True)
        except OSError:
            pass
        except (KeyError, TypeError, ValueError):
            print('EV delta conflict counts unavailable', flush=True)
        return state,batch
