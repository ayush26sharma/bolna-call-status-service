"""Ingestion and queries. All SQL lives here.

Every decision that concurrent requests could race on is made by Postgres inside a single
statement, never by reading a value into Python and writing it back.
"""

import logging

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.models import STATUS_RANK, Outcome, WebhookEvent

log = logging.getLogger(__name__)

# The primary key decides what a duplicate is. RETURNING yields a row only when this request
# inserted it. A concurrent copy of the same event waits for the first insert to commit, then
# gets no row back.
INSERT_EVENT = """
    INSERT INTO call_events (event_id, call_id, status, occurred_at, metadata)
    VALUES (%(event_id)s, %(call_id)s, %(status)s, %(occurred_at)s, %(metadata)s)
    ON CONFLICT (event_id) DO NOTHING
    RETURNING event_id
"""

# A redelivery is a duplicate only if it says the same thing as the stored event. Comparing as
# timestamptz and jsonb means the same instant written in another UTC offset, or the same
# metadata with its keys in another order, still matches.
SAME_PAYLOAD = """
    SELECT call_id = %(call_id)s
       AND status = %(status)s
       AND occurred_at = %(occurred_at)s
       AND metadata = %(metadata)s
    FROM call_events
    WHERE event_id = %(event_id)s
"""

# The ordering rule. A call's state is its event with the greatest
# (status rank, provider timestamp, event_id):
#   - rank first: a call only moves forward, and provider clocks can disagree, so a late or
#     skewed in-progress can never reopen a completed call;
#   - the timestamp decides between events of the same rank (completed vs failed);
#   - event_id breaks exact ties, so the result never depends on arrival order. COLLATE "C"
#     compares it byte by byte, whatever the database locale.
# The WHERE runs inside Postgres under the row lock that ON CONFLICT takes, and it is checked
# against the latest committed version of the row. Concurrent events for one call therefore
# can't overwrite each other, and two "first" events for a new call can't both insert it.
UPSERT_CALL = """
    INSERT INTO calls (call_id, status, status_rank, status_at, status_event_id)
    VALUES (%(call_id)s, %(status)s, %(rank)s, %(occurred_at)s, %(event_id)s)
    ON CONFLICT (call_id) DO UPDATE
    SET status = EXCLUDED.status,
        status_rank = EXCLUDED.status_rank,
        status_at = EXCLUDED.status_at,
        status_event_id = EXCLUDED.status_event_id,
        updated_at = now()
    WHERE (EXCLUDED.status_rank, EXCLUDED.status_at, EXCLUDED.status_event_id COLLATE "C")
        > (calls.status_rank, calls.status_at, calls.status_event_id COLLATE "C")
    RETURNING call_id
"""


def ingest(pool: ConnectionPool, event: WebhookEvent) -> Outcome:
    """Store one event and advance its call's state, in one transaction.

    If the state update failed after the event was stored on its own, the provider's retry
    would look like a duplicate and the state would never be updated. One transaction rules
    that out.
    """
    params = {
        "event_id": event.event_id,
        "call_id": event.call_id,
        "status": event.status,
        "occurred_at": event.timestamp,
        "metadata": Jsonb(event.metadata),
        "rank": STATUS_RANK[event.status],
    }
    with pool.connection() as conn, conn.transaction():
        if conn.execute(INSERT_EVENT, params).fetchone() is None:
            # Look the stored event up by event_id, not by the incoming call_id: a reused
            # event_id may belong to a different call.
            (same,) = conn.execute(SAME_PAYLOAD, params).fetchone()
            if same:
                return Outcome.DUPLICATE
            log.warning(
                "event_id %r was redelivered with a different payload; keeping the first one",
                event.event_id,
            )
            return Outcome.CONFLICT
        applied = conn.execute(UPSERT_CALL, params).fetchone() is not None
    return Outcome.APPLIED if applied else Outcome.STALE
