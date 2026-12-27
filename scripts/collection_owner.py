"""Keep a single change-feed owner. This never invokes an upstream API."""
from datetime import datetime, timezone
from pathlib import Path
from json import loads
import os

def choose(owner, mode, inventory, now):
    if owner in ('', 'actions') or mode == 'skip':
        return mode
    if owner == 'hold':
        return 'idle'
    if owner != 'cron':
        raise ValueError('unknown EV_STATUS_OWNER')
    if mode == 'status':
        raise ValueError('status belongs to the minute worker')
    if mode == 'full' or not inventory:
        return 'full'
    stamp = datetime.fromisoformat(inventory.replace('Z', '+00:00'))
    if stamp > now:
        raise ValueError('inventory clock is ahead')
    return 'full' if (now - stamp).total_seconds() >= 86400 else 'idle'

if __name__ == '__main__':
    manifest = Path('public/data/manifest.json')
    previous = loads(manifest.read_text()) if manifest.exists() else {}
    print(choose(os.environ.get('OWNER',''),os.environ['MODE'],
                 previous.get('inventoryUpdatedAt'),datetime.now(timezone.utc)))
