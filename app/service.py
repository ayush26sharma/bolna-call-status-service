"""Ingestion and queries. All SQL lives here.

Every decision that concurrent requests could race on is made by Postgres inside a single
statement, never by reading a value into Python and writing it back.
"""

import logging

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.models import Outcome, WebhookEvent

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


def ingest(pool: ConnectionPool, event: WebhookEvent) -> Outcome:
    """Store one event, in one transaction."""
    params = {
        "event_id": event.event_id,
        "call_id": event.call_id,
        "status": event.status,
        "occurred_at": event.timestamp,
        "metadata": Jsonb(event.metadata),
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
    return Outcome.RECORDED
