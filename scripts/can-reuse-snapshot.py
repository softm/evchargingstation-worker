"""Exit zero only when a code-only push can safely reuse recent status data."""
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def reusable_age(path, now=None, *, wait_near_expiry=False, sleep=time.sleep):
    try:
        manifest = json.loads(path.read_text())
        raw = manifest.get('statusCoverageAt')
        if not isinstance(raw, str):
            return None
        coverage = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        current = now or datetime.now(timezone.utc)
        age = (current - coverage).total_seconds()
        if wait_near_expiry and 210 <= age <= 300:
            # The public CDN may trail the private ledger by seconds. Wait
            # inside the same serialized job and recheck the local checkpoint.
            delay = 301 - int(age)
            print("Waiting for the 5-minute checkpoint (seconds)", delay, flush=True)
            sleep(delay)
            return reusable_age(path)
        if (manifest.get('generatedAt') and manifest.get('totalStations', 0) > 0
                and manifest.get('regions') and 0 <= age <= 300
                and all((path.parent / item['path']).is_file() for item in manifest['regions'])):
            return age
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def can_reuse(path, now=None, *, wait_near_expiry=False, sleep=time.sleep):
    return reusable_age(path, now, wait_near_expiry=wait_near_expiry, sleep=sleep) is not None


def push_mode(path, now=None):
    age = reusable_age(path, now)
    if age is None:
        return 'auto'
    # A repeat Pages build would hold the sole runner across the checkpoint.
    # The idle path yields to pending schedules, otherwise keeping one successor.
    return 'idle' if age >= 210 else 'skip'


if __name__ == '__main__':
    if '--push-mode' in sys.argv[2:]:
        print(push_mode(Path(sys.argv[1])))
        sys.exit(0)
    sys.exit(0 if can_reuse(Path(sys.argv[1]), wait_near_expiry="--wait-near-expiry" in sys.argv[2:]) else 1)
