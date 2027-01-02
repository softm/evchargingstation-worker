"""One successor per completed Pages publication. No credentials for the provider."""
import datetime as dt
import json
import os
import subprocess
import time

PERIOD = 300
LEAD = 25  # checkout/cache restore. The receiver enforces the actual 5 minute floor.
# The receiver waits for age >300 before collecting. Give it the whole
# 150..300s standby window for transport checks and replacement runners.
# #1476-1481: six runners failed their TLS probes in succession.
# Start probing after 150s, or immediately after a later verified deploy.
# Keep publication repair eligibility independent of this setup allowance.
STANDBY_LEAD = 150
REPAIR_LEAD = 90
REPO = 'softm/evchargingstation-worker'
WORKFLOW = 'repos/'+REPO+'/actions/workflows/collect-and-deploy.yml'

class DispatchRejected(RuntimeError):
    """GitHub explicitly failed to start the requested workflow."""


def gh(*args):
    if args[:3] != (WORKFLOW+'/dispatches', '--method', 'POST'):
        return subprocess.check_output(['gh','api',*args],timeout=25)
    try:
        return subprocess.check_output(['gh','api',*args],timeout=25,stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as exc:
        if (exc.stderr or b'').strip() == b'gh: Failed to run workflow dispatch (HTTP 500)':
            raise DispatchRejected('GitHub workflow dispatch HTTP 500') from exc
        raise


def dispatch_once_after_rejection(api, sleep, run_id, args):
    # #980 published successfully, but GitHub rejected its handoff. Reconcile
    # twice under the existing workflow lock. Never retry ambiguous delivery.
    print('::warning::GitHub dispatch HTTP 500. Checking for a successor.', flush=True)
    for delay in (10, 15):
        sleep(delay)
        if json.loads(api(WORKFLOW))['state'] != 'active':
            return 'disabled'
        runs = json.loads(api(WORKFLOW+'/runs?branch=main&per_page=12'))['workflow_runs']
        current = next((r for r in runs if r['id'] == run_id), None)
        if not current or current['status'] != 'in_progress':
            return 'superseded'
        if any(r['id'] != run_id and (r['status'] != 'completed'
               or r['run_number'] >= current['run_number']) for r in runs):
            return 'another run observed'
        if json.loads(api('repos/'+REPO+'/commits/main'))['sha'] != current['head_sha']:
            return 'superseded'
    api(*args)
    return 'requested after HTTP 500'

def retry_outputs(result, prior_failure):
    """Called only after a failed auto collection and a successful ledger save."""
    if result.get('status') != 'error':
        return {}
    # Never reuse a partial page from either inventory or status collection.
    # Allow one fresh run for a broken batch or temporary provider error.
    if result.get('code') in ('INCONSISTENT_PAGES', 'INCOMPLETE_PAGE', 'PAGE_MISMATCH',
                              'TEMPORARY_PROVIDER_ERROR') and not prior_failure:
        return {'retry': 'true'}
    if result.get('code') != 'NETWORK_ERROR':
        return {}
    outputs = {'retry': 'true'}
    try:
        stamp = dt.datetime.fromisoformat(result.get('attemptedAt', ''))
        if stamp.tzinfo is not None:
            outputs['failed_at'] = stamp.isoformat()
    except (TypeError, ValueError):
        pass  # Retain the original network backoff without a trusted clock.
    return outputs

def retry_due(current, failed_at, prior_failure, retry_coverage=None, recovery_seconds=None, connect_exhausted=False):
    try:
        stamp = dt.datetime.fromisoformat(failed_at)
        if stamp.tzinfo is not None and 0 <= current - stamp.timestamp() <= PERIOD:
            failed = stamp.timestamp()
            if not prior_failure:
                due = int(failed) + 60
                # #1134: the first runner exhausted setup three times, yet
                # spent 23s waiting after ledger save. Yield the existing
                # handoff now. The receiver is marked as a prior failure.
                if connect_exhausted and retry_coverage:
                    try:
                        base = dt.datetime.fromisoformat(retry_coverage)
                        if (base.tzinfo is not None and PERIOD <= failed - base.timestamp()
                                < 2 * PERIOD - 60):
                            return min(due, current + LEAD)
                    except (TypeError, ValueError, OverflowError, OSError):
                        pass
                return due
            # A delta can escalate to a multi-minute national rebuild. Count
            # that work toward the five-minute interval only on this handoff.
            # Dispatch no sooner than a minute after setup, with no extra POST.
            if (not retry_coverage and isinstance(recovery_seconds, str)
                    and 1 <= len(recovery_seconds) <= 4 and recovery_seconds.isascii()
                    and recovery_seconds.isdecimal() and not recovery_seconds.startswith('0')):
                wait = max(60, PERIOD - int(recovery_seconds))
                return current + min(PERIOD, wait + LEAD)
            base = dt.datetime.fromisoformat(retry_coverage)
            if base.tzinfo is not None:
                covered = int(base.timestamp())
                target = covered + 2 * PERIOD - 60
                # #1114 spent 49s waiting after three first-page connection
                # timeouts, leaving no room for another runner after #1115.
                # Allow 75s for runner startup, three timeouts and ledger save.
                if connect_exhausted:
                    early = target - 75
                    if covered + PERIOD <= failed < early and current <= target - LEAD:
                        # #1246: waiting until +465 left no time for the Pages
                        # build. Each eligible failure consumes a full set of
                        # connect timeouts and a saved ledger. No fast retry
                        # outside this bounded window.
                        return current + LEAD
                    # Preserve the earlier ordinary dispatch at +515s for
                    # failures in the remainder of the original 5–8m band.
                    if early <= failed <= target - 60 and current <= target - LEAD:
                        return target
                    # Reserve 50s before checks for setup and a complete
                    # response. The receiver still enforces the 10-minute limit.
                    if early <= failed < target and current <= target + 10:
                        return max(current, target) + LEAD
                # A repeated status-only failure in the last minute leaves
                # no time for another delta. Wait at least 60 seconds so
                # auto must rebuild against this checkpoint. This window
                # expires before the next dispatch, even on a fast runner.
                if target <= failed <= current < covered + 2 * PERIOD:
                    return current + 60 + LEAD
                # #1004: ledger save and runner setup crossed the ten-minute
                # boundary after all three status connections timed out. Only
                # the original last-minute failure qualifies, never a rebuild.
                expiry = covered + 2 * PERIOD
                if (connect_exhausted and target <= failed < expiry <= current
                        and current - failed <= 60):
                    return current + 60 + LEAD
                # Eligibility is measured when the request failed. Ledger
                # persistence and checkout may use the remaining lead time,
                # but must not push dispatch past its original deadline.
                if covered + PERIOD <= failed <= target - 60 and current <= target - LEAD:
                    return target
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return current + (PERIOD if prior_failure else 60)

def reconcile_missing_run(api, sleep, run_id, initial):
    """#1587 ended the chain on a stale list. Reconcile GETs before any POST."""
    print('::warning::EV handoff missing current run in list; checking individual run', flush=True)
    for delay, size in ((3, 20), (7, 30)):
        sleep(delay)
        if json.loads(api(WORKFLOW))['state'] != 'active':
            return 'disabled'
        current = json.loads(api(f'repos/{REPO}/actions/runs/{run_id}'))
        if (current.get('id') != run_id or current.get('head_branch') != 'main'
                or current.get('path') != '.github/workflows/collect-and-deploy.yml'
                or current.get('run_attempt') != 1 or not current.get('head_sha')
                or not isinstance(current.get('run_number'), int)
                or current.get('status') == 'completed'):
            return 'superseded'
        runs = json.loads(api(WORKFLOW+f'/runs?branch=main&per_page={size}'))['workflow_runs']
        if any(r['id'] != run_id and (r['status'] != 'completed' or
               r['run_number'] >= current['run_number']) for r in initial + runs):
            return 'another run observed'
        if current.get('status') != 'in_progress' or not runs:
            continue
        if json.loads(api(f'repos/{REPO}/commits/main'))['sha'] != current['head_sha']:
            return 'superseded'
        # Two independent negative list checks when this run is still absent.
        if size == 30 or any(r['id'] == run_id and r['status'] == 'in_progress' for r in runs):
            print('EV handoff ownership confirmed by run ID', flush=True)
            return None
    return 'unconfirmed'


def successor(coverage, run_id, now=time.time, sleep=time.sleep, api=gh, retry=False,
              prior_failure=False, failed_at=None, retry_coverage=None, minute_five=False,
              recovery_seconds=None, connect_exhausted=False, standby=False,
              repair_publication=False):
    if retry:
        due=retry_due(int(now()), failed_at, prior_failure, retry_coverage, recovery_seconds,
                      connect_exhausted)
    else:
        stamp=dt.datetime.fromisoformat(coverage.replace('Z','+00:00'))
        if stamp.tzinfo is None or stamp.timestamp()>now()+5:
            raise ValueError('Invalid coverage clock')
        due=int(stamp.timestamp())+PERIOD
    # Retry due times already include the normal LEAD. Never advance them
    # by the standby allowance. No second workflow or parallel writer.
    lead = STANDBY_LEAD if standby and not retry else LEAD
    # Production only. First failure hands off immediately after accounting.
    # An early publication repair can rebuild the same validated release once.
    # Never change the checkpoint or start a second feed.
    repair = repair_publication and not retry and due-int(now()) > REPAIR_LEAD
    immediate = repair or (standby and retry and not prior_failure)
    delay=0 if immediate else max(0,due-lead-int(now()))
    if immediate:
        print('EV immediate recovery', 'publication' if repair else 'collection', flush=True)
    print('Next collection UTC',dt.datetime.fromtimestamp(due,dt.timezone.utc).isoformat(),
          'wait seconds',delay,flush=True)
    if delay: sleep(delay)
    if json.loads(api(WORKFLOW))['state']!='active':
        return 'disabled'
    runs=json.loads(api(WORKFLOW+'/runs?branch=main&per_page=12'))['workflow_runs']
    # The repository-wide concurrency lock covers this job. Yield to an
    # already queued run, especially a GitHub-generated schedule event.
    if any(r['id']!=run_id and r['status']!='completed' for r in runs):
        return 'another run pending'
    if not any(r['id']==run_id and r['status'] in ('in_progress','queued') for r in runs):
        reason = reconcile_missing_run(api, sleep, run_id, runs)
        if reason:
            return reason
    args = (WORKFLOW+'/dispatches','--method','POST','-f','ref=main',
        '-f','inputs[collection_mode]=' + ('skip' if repair else 'auto'),'-f',f'inputs[due_epoch]={due}',
        '-f','inputs[network_retry]='+str(retry).lower(),
        *(['-f', 'inputs[minute_five]=true'] if retry and minute_five else []))
    try:
        api(*args)
    except DispatchRejected:
        return dispatch_once_after_rejection(api, sleep, run_id, args)
    return 'requested'

if __name__=='__main__':
    if os.environ['GITHUB_REPOSITORY']!=REPO or os.environ['GITHUB_REF']!='refs/heads/main':
        raise SystemExit('Wrong deployment target')
    print('Successor:',successor(
        os.environ['COVERAGE'],int(os.environ['GITHUB_RUN_ID']),
        standby=True,
        repair_publication=os.environ.get('REPAIR_PUBLICATION')=='true',
        minute_five=os.environ.get('RETRY_MINUTE_FIVE')=='true',
        retry=os.environ.get('NETWORK_RETRY')=='true',
        prior_failure=os.environ.get('PRIOR_FAILURE')=='true',
        failed_at=os.environ.get('FAILED_AT'),
        retry_coverage=os.environ.get('RETRY_COVERAGE'),
        connect_exhausted=os.environ.get('CONNECT_EXHAUSTED') == 'true',
        recovery_seconds=os.environ.get('RECOVERY_SECONDS')))
