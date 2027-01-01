"""Exit zero only when a code-only push can safely reuse recent status data."""
import json
import os
from http.client import HTTPSConnection
from urllib.parse import urlsplit
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.next_collection import PERIOD, STANDBY_LEAD

STANDBY_AGE = PERIOD - STANDBY_LEAD


def reusable_age(path, now=None, *, wait_near_expiry=False, sleep=time.sleep, automatic=False):
    try:
        manifest = json.loads(path.read_text())
        raw = manifest.get('statusCoverageAt')
        if not isinstance(raw, str):
            return None
        coverage = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        current = now or datetime.now(timezone.utc)
        age = (current - coverage).total_seconds()
        start = STANDBY_AGE if automatic else 210
        if wait_near_expiry and start <= age <= PERIOD:
            # The public CDN may trail the private ledger by seconds. Wait
            # inside the same serialized job and recheck the local checkpoint.
            delay = PERIOD + 1 - int(age)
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


def can_reuse(path, now=None, *, wait_near_expiry=False, sleep=time.sleep, automatic=False):
    return reusable_age(path, now, wait_near_expiry=wait_near_expiry, sleep=sleep, automatic=automatic) is not None


def push_mode(path, now=None):
    age = reusable_age(path, now)
    if age is None:
        return 'auto'
    # A repeat Pages build would hold the sole runner across the checkpoint.
    # The idle path yields to pending schedules, otherwise keeping one successor.
    return 'idle' if age >= 210 else 'skip'


def repairable(path, due, now=None):
    # A newer cache supersedes the failed upload. Do not publish an older
    # cache, a failed attempt or a snapshot near its next collection slot.
    current = now or datetime.now(timezone.utc)
    age = reusable_age(path, current)
    if age is None or age >= 180:
        return False
    try:
        manifest = json.loads(path.read_text())
        attempt = json.loads((path.parent / 'collection-attempt.json').read_text())
        stamp = datetime.fromisoformat(manifest['statusCoverageAt'])
        return (manifest.get('mode') == 'snapshot' and attempt.get('status') == 'success'
                and attempt.get('code') is None and int(stamp.timestamp()) + 300 == int(due))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def transport_ready(connect=HTTPSConnection):
    # No HTTP request, key, query string, or response body. Test the same
    # host as the collector with certificate verification enabled.
    from server.client import API_BASE
    for attempt in (1, 2):
        conn = connect(urlsplit(API_BASE).hostname, timeout=3)
        try:
            conn.connect()
            return True
        except TimeoutError:
            print('EV preflight connect timeout', attempt, flush=True)
        except OSError:
            # Only repeated setup timeouts are a proven rotation signal.
            return True
        finally:
            conn.close()
    return False


def yield_runner(path, env, now=None, probe=transport_ready):
    # Only the automatic, serialized production path interprets exit 0 as
    # idle. A push may interpret it as permission to republish old bytes.
    if not (env.get('GITHUB_REPOSITORY') == 'softm/evchargingstation-worker'
            and env.get('GITHUB_REF') == 'refs/heads/main'
            and env.get('GITHUB_RUN_ATTEMPT') == '1'
            and env.get('MODE') == 'auto' and env.get('OWNER', '') in ('', 'actions')
            and env.get('HANDOFF') and env.get('KEY_READY') == 'true'
            and (env.get('EVENT') == 'schedule' or (env.get('EVENT') == 'workflow_dispatch'
                 and env.get('GITHUB_ACTOR') == 'github-actions[bot]'))):
        return False
    try:
        manifest = json.loads(path.read_text())
        stamp = datetime.fromisoformat(manifest['statusCoverageAt'])
        age = ((now or datetime.now(timezone.utc)) - stamp).total_seconds()
        # Stop rotating by +420 to reserve 180s for a real attempt, build
        # and verification. Never suppress a required cold start.
        if not (STANDBY_AGE <= age < 420 and manifest.get('mode') == 'snapshot'
                and manifest.get('totalStations', 0) > 0 and manifest.get('regions')
                and all((path.parent / r['path']).is_file() for r in manifest['regions'])):
            return False
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
    if probe():
        return False
    print('::warning::EV standby rotation after 2 connect timeouts; no collection or publication',
          'coverage', stamp.isoformat(), 'age', int(age), flush=True)
    return True


if __name__ == '__main__':
    if '--repair' in sys.argv[2:]:
        sys.exit(0 if repairable(Path(sys.argv[1]), os.getenv('DUE_EPOCH')) else 1)
    if '--push-mode' in sys.argv[2:]:
        print(push_mode(Path(sys.argv[1])))
        sys.exit(0)
    if '--wait-near-expiry' in sys.argv[2:]:
        if yield_runner(Path(sys.argv[1]), os.environ):
            sys.exit(0)  # idle -> clock -> one successor, never a receipt
    automatic = (os.getenv('EVENT') == 'schedule' or
                 (os.getenv('EVENT') == 'workflow_dispatch' and
                  os.getenv('GITHUB_ACTOR') == 'github-actions[bot]'))
    sys.exit(0 if can_reuse(Path(sys.argv[1]), automatic=automatic,
                            wait_near_expiry="--wait-near-expiry" in sys.argv[2:]) else 1)
