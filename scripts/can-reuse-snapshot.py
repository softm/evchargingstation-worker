"""Exit zero only when a code-only push can safely reuse recent status data."""
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def can_reuse(path, now=None, *, wait_near_expiry=False, sleep=time.sleep):
    try:
        manifest = json.loads(path.read_text())
        raw = manifest.get('statusCoverageAt')
        if not isinstance(raw, str):
            return False
        coverage = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        current = now or datetime.now(timezone.utc)
        age = (current - coverage).total_seconds()
        if wait_near_expiry and 210 <= age <= 300:
            # The public CDN may trail the private ledger by seconds. Wait
            # inside the same serialized job and recheck the local checkpoint.
            delay = 301 - int(age)
            print("Waiting for the 5-minute checkpoint (seconds)", delay, flush=True)
            sleep(delay)
            return can_reuse(path)
        return bool(manifest.get('generatedAt') and manifest.get('totalStations', 0) > 0
                    and manifest.get('regions') and 0 <= age <= 300
                    and all((path.parent / item['path']).is_file() for item in manifest['regions']))
    except (OSError, ValueError, KeyError, TypeError):
        return False


if __name__ == '__main__':
    sys.exit(0 if can_reuse(Path(sys.argv[1]), wait_near_expiry="--wait-near-expiry" in sys.argv[2:]) else 1)
