"""Store bounded collection counters outside public Pages. No API input or output."""
from pathlib import Path
import json
import os

budget = Path('.cache/evchargingstation/budget.json')
receipt = Path('.cache/ev-candidate.json')

def usage():
    row = json.loads(budget.read_text()) if budget.exists() else {}
    return row.get('date',''),int(row.get('calls',0))

def record():
    stamp, used = usage()
    old = json.loads(Path('.cache/before-ev.json').read_text())
    manifest = json.loads(Path('public/data/manifest.json').read_text())
    calls = used - (old[1] if stamp == old[0] else 0)
    assert calls >= 0, 'KST ledger went backwards'
    item = dict(day=stamp,used=used,originCalls=calls,coverage=manifest['statusCoverageAt'],
                run=os.environ['GITHUB_RUN_ID'],outcome='success',event=os.environ['GITHUB_EVENT_NAME'],published=False)
    for field in ('statusRegressions', 'statusConflicts'):
        if manifest.get(field):
            item[field] = manifest[field]
    receipt.write_text(json.dumps(item))
    print('Collected snapshot',json.dumps(item))

if __name__ == '__main__':
    if os.environ.get('RECORD')=='true':
        record()
    else:
        Path('.cache/before-ev.json').write_text(json.dumps(usage()))
