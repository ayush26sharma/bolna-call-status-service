"""Concurrent and failing deliveries.

Providers deliver in parallel and retry. Nothing here relies on locks in Python, so these tests
send the same Postgres many transactions at once and check that nothing is lost, applied twice,
or left half-written.
"""

import random
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool

import app.main
from app.db import make_pool
from app.main import create_app
from app.models import Outcome, WebhookEvent
from app.service import ingest

LIFECYCLE = [
    ("initiated", "2024-01-15T10:30:00Z"),
    ("ringing", "2024-01-15T10:30:05Z"),
    ("in-progress", "2024-01-15T10:30:10Z"),
    ("completed", "2024-01-15T10:31:00Z"),
]


def ev(call_id, event_id, status, timestamp):
    return WebhookEvent(event_id=event_id, call_id=call_id, status=status, timestamp=timestamp)


def deliver_concurrently(pool, events, workers=16):
    """Hold every worker until all deliveries are queued, then release them together."""
    start = threading.Event()

    def deliver(event):
        start.wait()
        return ingest(pool, event)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(deliver, event) for event in events]
        start.set()
        return [future.result() for future in futures]


def status_of(db, call_id):
    return db.execute("SELECT status FROM calls WHERE call_id = %s", (call_id,)).fetchone()[0]


def test_shuffled_burst_with_duplicates_converges(pool, db):
    calls = [f"call_{n}" for n in range(10)]
    events = [ev(call, f"{call}_{status}", status, ts) for call in calls for status, ts in LIFECYCLE]
    deliveries = events * 3  # every event arrives three times
    random.shuffle(deliveries)

    outcomes = Counter(deliver_concurrently(pool, deliveries))

    assert outcomes[Outcome.DUPLICATE] == len(deliveries) - len(events)
    assert db.execute("SELECT count(*) FROM call_events").fetchone()[0] == len(events)
    assert all(status_of(db, call) == "completed" for call in calls)


def test_completed_wins_a_race_with_many_earlier_events_on_one_call(pool, db):
    # The lost-update shape: if any request read the state and wrote it back, some round would end
    # with a later in-progress or ringing overwriting completed.
    for round_ in range(20):
        call = f"hot_{round_}"
        ingest(pool, ev(call, f"{call}_initiated", "initiated", "2024-01-15T10:30:00Z"))
        racing = [ev(call, f"{call}_completed", "completed", "2024-01-15T10:31:00Z")]
        racing += [ev(call, f"{call}_p{i}", "in-progress", "2024-01-15T10:30:10Z") for i in range(15)]
        racing += [ev(call, f"{call}_r{i}", "ringing", "2024-01-15T10:30:05Z") for i in range(15)]
        random.shuffle(racing)

        deliver_concurrently(pool, racing)

        assert status_of(db, call) == "completed"


def test_failed_state_update_stores_nothing_and_the_retry_succeeds(scoped_url, db):
    event = {
        "event_id": "evt_1",
        "call_id": "call_1",
        "status": "completed",
        "timestamp": "2024-01-15T10:31:00Z",
    }
    with TestClient(create_app(scoped_url), raise_server_exceptions=False) as client:
        # Make the state update fail after the event insert, inside the same transaction.
        db.execute("ALTER TABLE calls ADD CONSTRAINT reject_completed CHECK (status <> 'completed')")
        assert client.post("/webhooks/call-status", json=event).status_code == 500
        # The event insert rolled back too, so the provider's retry is not mistaken for a duplicate.
        assert db.execute("SELECT count(*) FROM call_events").fetchone()[0] == 0

        db.execute("ALTER TABLE calls DROP CONSTRAINT reject_completed")
        assert client.post("/webhooks/call-status", json=event).json()["result"] == "applied"
        assert client.get("/calls/call_1").json()["status"] == "completed"


def test_failed_schema_setup_closes_opened_pool(scoped_url, monkeypatch):
    opened_pools = []

    def tracking_make_pool(url: str):
        p = make_pool(url)
        opened_pools.append(p)
        return p

    monkeypatch.setattr(app.main, "make_pool", tracking_make_pool)
    read_only_url = make_conninfo(
        scoped_url,
        options=f"{psycopg.conninfo.conninfo_to_dict(scoped_url)['options']} -c default_transaction_read_only=on",
    )

    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        with TestClient(create_app(read_only_url)):
            pass

    assert len(opened_pools) == 1
    assert opened_pools[0].closed is True


def test_database_unavailable_returns_503_and_retry_succeeds(scoped_url):
    event = {
        "event_id": "evt_1",
        "call_id": "call_1",
        "status": "completed",
        "timestamp": "2024-01-15T10:31:00Z",
    }
    with TestClient(create_app(scoped_url), raise_server_exceptions=False) as client:
        saturated = ConnectionPool(scoped_url, min_size=1, max_size=1, timeout=0.1, open=True)
        original_pool = client.app.state.pool
        client.app.state.pool = saturated
        try:
            with saturated.connection():
                assert client.post("/webhooks/call-status", json=event).status_code == 503
                assert client.get("/health").status_code == 503

            assert client.post("/webhooks/call-status", json=event).json()["result"] == "applied"
            assert client.get("/health").status_code == 200
            assert client.get("/calls/call_1").json()["status"] == "completed"
        finally:
            client.app.state.pool = original_pool
            saturated.close()
