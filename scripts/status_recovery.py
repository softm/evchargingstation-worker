"""Bounded recovery for a moving national feed. No public writes."""
import time
from scripts.cadence import project, require
from server.client import CollectionError, OpenDataClient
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


def resolve(client, rows, batch, deadline, metrics):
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
        for row in info.items:
            key = record_key(row)
            require(text(row['statId']) == station and key not in seen, 'INVALID_INVENTORY')
            seen.add(key)
            if key not in unknown:
                continue
            require(flag(row.get('delYn')) is False, 'INACTIVE_OR_UNKNOWN')
            owner = text(row.get('busiId'))
            require(owner and owner == incoming[key][2], 'ID_COLLISION')
            status, stamp = text(row.get('stat')), text(row.get('statUpdDt'))
            if not status or not timestamp(stamp):
                metrics['inventoryIssue'] = ('missingStatus' if not status else
                                             'invalidTime' if stamp else 'missingTime')
                raise CollectionError('INVALID_STATUS', 'Invalid station inventory status')
            additions[key] = dict(statUpdDt=stamp, stat=status, busiId=owner)
    metrics['resolved'] = len(additions)
    require(len(additions) == len(unknown), 'UNRESOLVED_CHARGER')
    return additions




class ShadowClient(OpenDataClient):
    """Only the test runner uses strict cross-page total checks."""
    def _page(self, operation, page_no, parameters):
        page = super()._page(operation, page_no, parameters)
        if operation == 'getChargerStatus':
            if page_no == 1:
                self.first_total = page.total_count
            require(page.total_count == self.first_total, 'MOVING_TOTAL')
        return page
