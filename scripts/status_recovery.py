"""Bounded recovery for a moving national feed. No public writes."""
import time
from scripts.cadence import project, require
from server.client import CollectionError, OpenDataClient, iso
from server.collector import record_key, text, flag, timestamp

DRIFT = {'PAGE_MISMATCH', 'INCOMPLETE_PAGE', 'DUPLICATE_STATUS', 'MOVING_TOTAL'}


def complete_feed(client, period, deadline, metrics):
    # Never stitch partial pages from two reads. Keep the original slot start
    # separate from the later successful batch's coverage timestamp.
    for attempt in range(2):
        require(time.time() < deadline, 'SLOT_OVERRUN')
        try:
            batch = client.fetch_all('getChargerStatus', period=period)
            require(batch.items, 'EMPTY_NATIONAL_STATUS')
            require(batch.total_count == len(batch.items), 'PAGE_MISMATCH')
            project(batch.items)
            return batch
        except CollectionError as exc:
            if exc.code not in DRIFT or attempt or time.time()+10 >= deadline:
                raise
            metrics.setdefault('discarded', []).append(exc.code)


def resolve(client, rows, batch, deadline, metrics, evidence):
    # Only the official station response can add an unknown identity.
    # Stage additions until both the replay and the reference merger agree.
    incoming = project(batch.items)
    unknown = incoming.keys() - rows.keys()
    additions = {}
    metrics['unknown'] = len(unknown)
    for station in sorted({k.split('\x1f')[0] for k in unknown}):
        require(time.time()+10 < deadline, 'INVENTORY_TIMEOUT')
        info = client.fetch_all('getChargerInfo', statId=station)
        require(info.total_count == len(info.items), 'INCOMPLETE_INVENTORY')
        seen = set()
        selected = []
        for row in info.items:
            key = record_key(row)
            require(text(row['statId']) == station and key not in seen, 'INVALID_INVENTORY')
            seen.add(key)
            if key not in unknown:
                continue
            selected.append((key, row))
        # Inspect all requested identities in this complete station response.
        # A malformed sibling must not be attributed to the entire station.
        issue = None
        for key, row in selected:
            require(flag(row.get('delYn')) is False, 'INACTIVE_OR_UNKNOWN')
            owner = text(row.get('busiId'))
            require(owner and owner == incoming[key][2], 'ID_COLLISION')
            status, stamp = text(row.get('stat')), text(row.get('statUpdDt'))
            changed = timestamp(stamp)
            detail = evidence[key] = dict(status=status if status in ('0','1','2','3','4','5','6','9') else None,
                                        sourceTime=changed, observedAt=iso(info.completed_at))
            if not status or not changed:
                detail['issue'] = ('missingStatus' if not status else
                                   'invalidTime' if stamp else 'missingTime')
                issue = issue or detail['issue']
                continue
            additions[key] = dict(statUpdDt=stamp, stat=status, busiId=owner)
        if issue:
            metrics['inventoryIssue'] = issue
            raise CollectionError('INVALID_STATUS', 'Invalid station inventory status')
    metrics['resolved'] = len(additions)
    require(len(additions) == len(unknown), 'UNRESOLVED_CHARGER')
    return additions




class ShadowClient(OpenDataClient):
    """Only the test runner uses strict cross-page total checks."""
    def _page(self, operation, page_no, parameters):
        page = super()._page(operation, page_no, parameters)
        if operation == 'getChargerStatus':
            expected = min(self.page_size, max(0, page.total_count-(page_no-1)*self.page_size))
            if len(page.items) != expected:
                print('EV rejected page', page_no, 'period', parameters.get('period'),
                      'reported', page.total_count, 'expected', expected,
                      'received', len(page.items), flush=True)
            if page_no == 1:
                self.first_total = page.total_count
            require(page.total_count == self.first_total, 'MOVING_TOTAL')
        return page
