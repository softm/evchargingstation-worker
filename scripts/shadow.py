"""Capture only the status fields of a successful batch on the ephemeral runner."""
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

class ComparisonCollector(Collector):
    def _delta(self, old):
        state,batch=super()._delta(old)
        try:
            atomic_json(Path('.cache/ev-comparison-input.json'),comparison(old,state,batch))
        except (OSError,ValueError,TypeError,KeyError):
            # Never make the current public collector depend on the trial reader.
            pass
        return state,batch
