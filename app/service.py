"""Ingestion and queries. All SQL lives here.

Every decision that concurrent requests could race on is made by Postgres inside a single
statement, never by reading a value into Python and writing it back.
"""

import logging
from datetime import UTC

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.models import FINAL_RANK, STATUS_RANK, CallEvent, CallState, Outcome, WebhookEvent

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

# A redelivery is a duplicate if it reports the same fact as the stored event: the same call,
# status and time. Comparing as timestamptz means the same instant written in another UTC offset
# still matches. Metadata is compared separately: it doesn't decide the state and may differ
# between deliveries (a retry counter, say), so a difference there is only logged.
SAME_EVENT = """
    SELECT call_id = %(call_id)s
       AND status = %(status)s
       AND occurred_at = %(occurred_at)s,
           metadata = %(metadata)s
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

# The foreign key guarantees the winning event exists, so the join always finds it.
SELECT_CALL = """
    SELECT c.call_id, c.status, c.status_rank, c.status_at, c.status_event_id, c.updated_at,
           winner.metadata,
           EXISTS (SELECT 1 FROM call_events e WHERE e.call_id = c.call_id AND e.status = 'completed')
       AND EXISTS (SELECT 1 FROM call_events e WHERE e.call_id = c.call_id AND e.status = 'failed')
           AS terminal_conflict
    FROM calls c
    JOIN call_events winner ON winner.event_id = c.status_event_id
    WHERE c.call_id = %s
"""

SELECT_EVENTS = """
    SELECT event_id, status, occurred_at, received_at, metadata
    FROM call_events
    WHERE call_id = %s
    ORDER BY occurred_at, received_at, event_id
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
            same_fact, same_metadata = conn.execute(SAME_EVENT, params).fetchone()
            if not same_fact:
                log.warning(
                    "event_id %r was reused for a different call, status or time; "
                    "keeping the first",
                    event.event_id,
                )
                return Outcome.CONFLICT
            if not same_metadata:
                log.warning(
                    "event_id %r was redelivered with different metadata; keeping the first",
                    event.event_id,
                )
            return Outcome.DUPLICATE
        applied = conn.execute(UPSERT_CALL, params).fetchone() is not None
    return Outcome.APPLIED if applied else Outcome.STALE


def get_call(pool: ConnectionPool, call_id: str) -> CallState | None:
    with pool.connection() as conn:
        row = conn.cursor(row_factory=dict_row).execute(SELECT_CALL, (call_id,)).fetchone()
    if row is None:
        return None
    return CallState(
        call_id=row["call_id"],
        status=row["status"],
        status_at=row["status_at"].astimezone(UTC),
        status_event_id=row["status_event_id"],
        metadata=row["metadata"],
        is_terminal=row["status_rank"] == FINAL_RANK,
        terminal_conflict=row["terminal_conflict"],
        updated_at=row["updated_at"].astimezone(UTC),
    )


def get_events(pool: ConnectionPool, call_id: str) -> list[CallEvent]:
    """Every distinct event received for the call, in the order they happened."""
    with pool.connection() as conn:
        rows = conn.cursor(row_factory=dict_row).execute(SELECT_EVENTS, (call_id,)).fetchall()
    return [
        CallEvent(
            event_id=r["event_id"],
            status=r["status"],
            timestamp=r["occurred_at"].astimezone(UTC),
            received_at=r["received_at"].astimezone(UTC),
            metadata=r["metadata"],
        )
        for r in rows
    ]
