"""One successor per completed Pages publication. No credentials for the provider."""
import datetime as dt
import json
import os
import subprocess
import time

PERIOD = 300
LEAD = 25  # checkout/cache restore. The receiver enforces the actual 5 minute floor.
REPO = 'softm/evchargingstation-worker'
WORKFLOW = 'repos/'+REPO+'/actions/workflows/collect-and-deploy.yml'

def gh(*args):
    return subprocess.check_output(['gh','api',*args],timeout=25)

def retry_due(current, failed_at, prior_failure):
    if prior_failure:
        return current + PERIOD
    # Count ledger persistence and runner setup toward the first retry only.
    try:
        stamp = dt.datetime.fromisoformat(failed_at)
        if stamp.tzinfo is not None and 0 <= current - stamp.timestamp() <= PERIOD:
            return int(stamp.timestamp()) + 60
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return current + 60

def successor(coverage, run_id, now=time.time, sleep=time.sleep, api=gh, retry=False, prior_failure=False, failed_at=None):
    if retry:
        due=retry_due(int(now()), failed_at, prior_failure)
    else:
        stamp=dt.datetime.fromisoformat(coverage.replace('Z','+00:00'))
        if stamp.tzinfo is None or stamp.timestamp()>now()+5:
            raise ValueError('Invalid coverage clock')
        due=int(stamp.timestamp())+PERIOD
    delay=max(0,due-LEAD-int(now()))
    print('Next collection UTC',dt.datetime.fromtimestamp(due,dt.timezone.utc).isoformat(),
          'wait seconds',delay,flush=True)
    if delay: sleep(delay)
    if json.loads(api(WORKFLOW))['state']!='active':
        return 'disabled'
    runs=json.loads(api(WORKFLOW+'/runs?branch=main&per_page=12'))['workflow_runs']
    # The repository-wide concurrency lock covers this job. Yield to an
    # already queued run, especially a GitHub-generated schedule event.
    if not runs or any(r['id']!=run_id and r['status']!='completed' for r in runs):
        return 'another run pending'
    if not any(r['id']==run_id and r['status'] in ('in_progress','queued') for r in runs):
        return 'superseded'
    # Never retry a POST after uncertain delivery.
    api(WORKFLOW+'/dispatches','--method','POST','-f','ref=main',
        '-f','inputs[collection_mode]=auto','-f',f'inputs[due_epoch]={due}',
        '-f','inputs[network_retry]='+str(retry).lower())
    return 'requested'

if __name__=='__main__':
    if os.environ['GITHUB_REPOSITORY']!=REPO or os.environ['GITHUB_REF']!='refs/heads/main':
        raise SystemExit('Wrong deployment target')
    print('Successor:',successor(os.environ['COVERAGE'],int(os.environ['GITHUB_RUN_ID']),
                                 retry=os.environ.get('NETWORK_RETRY')=='true',
        prior_failure=os.environ.get('PRIOR_FAILURE')=='true',
        failed_at=os.environ.get('FAILED_AT')))
