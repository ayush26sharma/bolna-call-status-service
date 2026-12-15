"""Duplicates and ordering, through the HTTP API, on a real Postgres."""

import itertools

import pytest

WEBHOOK = "/webhooks/call-status"

# A normal call: each status with the provider timestamp it happened at.
LIFECYCLE = [
    ("initiated", "2024-01-15T10:30:00Z"),
    ("ringing", "2024-01-15T10:30:05Z"),
    ("in-progress", "2024-01-15T10:30:10Z"),
    ("completed", "2024-01-15T10:31:00Z"),
]


def event(event_id, status, timestamp, call_id="call_1", **fields):
    return {"event_id": event_id, "call_id": call_id, "status": status, "timestamp": timestamp, **fields}


def send(client, payload, expected_status=200):
    response = client.post(WEBHOOK, json=payload)
    assert response.status_code == expected_status, response.text
    return response.json()


def current(client, call_id="call_1"):
    response = client.get(f"/calls/{call_id}")
    assert response.status_code == 200, response.text
    return response.json()


def history_of(client, call_id="call_1"):
    response = client.get(f"/call-events/{call_id}")
    assert response.status_code == 200, response.text
    return response.json()


def stored_events(db):
    return db.execute("SELECT count(*) FROM call_events").fetchone()[0]


# Duplicates


def test_redelivered_event_is_acknowledged_and_stored_once(client, db):
    payload = event("evt_1", "ringing", "2024-01-15T10:30:05Z", metadata={"attempt": 1})
    assert send(client, payload)["result"] == "applied"
    assert send(client, payload)["result"] == "duplicate"
    assert stored_events(db) == 1
    assert current(client)["status"] == "ringing"


@pytest.mark.parametrize(
    "retry",
    [
        pytest.param({"timestamp": "2024-01-15T16:00:05+05:30"}, id="same instant, other UTC offset"),
        pytest.param({"metadata": {"b": 2, "a": 1}}, id="same metadata, keys reordered"),
    ],
)
def test_equivalent_redelivery_is_a_duplicate(client, db, retry):
    first = event("evt_1", "ringing", "2024-01-15T10:30:05Z", metadata={"a": 1, "b": 2})
    send(client, first)
    assert send(client, {**first, **retry})["result"] == "duplicate"
    assert stored_events(db) == 1


def test_redelivery_with_different_metadata_is_a_duplicate_and_the_first_kept(client, db):
    # Metadata doesn't decide the state and may change between deliveries (a retry counter, say).
    # Rejecting the retry would only make the provider send it again.
    first = event("evt_1", "ringing", "2024-01-15T10:30:05Z", metadata={"attempt": 1})
    send(client, first)
    assert send(client, {**first, "metadata": {"attempt": 2}})["result"] == "duplicate"
    assert stored_events(db) == 1
    assert history_of(client)[0]["metadata"] == {"attempt": 1}


@pytest.mark.parametrize(
    "different_field",
    [
        pytest.param({"status": "completed"}, id="different status"),
        pytest.param({"timestamp": "2024-01-15T10:31:00Z"}, id="different timestamp"),
    ],
)
def test_event_id_reused_for_a_different_fact_is_rejected_and_the_first_kept(
    client, db, different_field
):
    first = event("evt_1", "ringing", "2024-01-15T10:30:05Z", metadata={"attempt": 1})
    send(client, first)
    send(client, {**first, **different_field}, expected_status=409)
    assert current(client)["status"] == "ringing"
    assert stored_events(db) == 1
    assert history_of(client)[0]["metadata"] == {"attempt": 1}


def test_event_id_reused_for_another_call_is_rejected(client):
    send(client, event("evt_1", "ringing", "2024-01-15T10:30:05Z"))
    reused = event("evt_1", "ringing", "2024-01-15T10:30:05Z", call_id="call_2")
    send(client, reused, expected_status=409)
    assert client.get("/calls/call_2").status_code == 404
    assert current(client)["status"] == "ringing"


# Ordering


def test_late_in_progress_does_not_overwrite_completed(client):
    # The example from the brief.
    assert send(client, event("evt_c", "completed", "2024-01-15T10:31:00Z"))["result"] == "applied"
    assert send(client, event("evt_p", "in-progress", "2024-01-15T10:30:10Z"))["result"] == "stale"
    assert current(client)["status"] == "completed"
    history = history_of(client, "call_1")
    assert [e["event_id"] for e in history] == ["evt_p", "evt_c"]  # kept, in the order they happened


@pytest.mark.parametrize("order", list(itertools.permutations(range(len(LIFECYCLE)))))
def test_every_arrival_order_ends_completed(client, order):
    for i in order:
        status, timestamp = LIFECYCLE[i]
        send(client, event(f"evt_{status}", status, timestamp))
    state = current(client)
    assert state["status"] == "completed"
    assert state["status_event_id"] == "evt_completed"


@pytest.mark.parametrize("completed_first", [True, False])
def test_clock_skew_cannot_reopen_a_completed_call(client, completed_first):
    # The provider stamped in-progress 5 s after completed. The lifecycle rank decides, not the clock.
    completed = event("evt_c", "completed", "2024-01-15T10:31:00Z")
    skewed = event("evt_p", "in-progress", "2024-01-15T10:31:05Z")
    for payload in [completed, skewed] if completed_first else [skewed, completed]:
        send(client, payload)
    assert current(client)["status"] == "completed"


@pytest.mark.parametrize(
    ("first", "late"),
    [("failed", "ringing"), ("in-progress", "ringing"), ("completed", "initiated")],
)
def test_a_late_lower_status_never_regresses_the_call(client, first, late):
    send(client, event("evt_first", first, "2024-01-15T10:30:20Z"))
    assert send(client, event("evt_late", late, "2024-01-15T10:30:05Z"))["result"] == "stale"
    assert current(client)["status"] == first


@pytest.mark.parametrize("completed_first", [True, False])
def test_completed_vs_failed_the_later_timestamp_wins_in_either_order(client, completed_first):
    # Give the earlier event the larger event_id ("evt_z" > "evt_a"), so the timestamp must win
    # rather than the event_id tie-breaker agreeing by coincidence.
    completed = event("evt_z", "completed", "2024-01-15T10:31:00Z")
    failed = event("evt_a", "failed", "2024-01-15T10:31:30Z")
    for payload in [completed, failed] if completed_first else [failed, completed]:
        send(client, payload)
    state = current(client)
    assert state["status"] == "failed"
    assert state["status_event_id"] == "evt_a"
    assert state["terminal_conflict"] is True


@pytest.mark.parametrize("later_first", [True, False])
def test_same_status_keeps_the_later_timestamp_in_either_order(client, later_first):
    earlier = event("evt_z", "in-progress", "2024-01-15T10:30:10Z")
    later = event("evt_a", "in-progress", "2024-01-15T10:30:25Z")
    for payload in [later, earlier] if later_first else [earlier, later]:
        send(client, payload)
    state = current(client)
    assert state["status"] == "in-progress"
    assert state["status_at"] == "2024-01-15T10:30:25Z"
    assert state["status_event_id"] == "evt_a"


@pytest.mark.parametrize("completed_first", [True, False])
def test_completed_vs_failed_at_the_same_instant_is_decided_by_event_id(client, completed_first):
    completed = event("evt_a", "completed", "2024-01-15T10:31:00Z")
    failed = event("evt_b", "failed", "2024-01-15T10:31:00Z")
    for payload in [completed, failed] if completed_first else [failed, completed]:
        send(client, payload)
    # The larger event_id wins, whichever arrived first.
    assert current(client)["status_event_id"] == "evt_b"


def test_statuses_sharing_one_timestamp_end_completed(client):
    for status, _ in reversed(LIFECYCLE):
        send(client, event(f"evt_{status}", status, "2024-01-15T10:30:00Z"))
    assert current(client)["status"] == "completed"


# Reading


def test_state_carries_the_metadata_of_the_event_that_set_it(client):
    send(client, event("evt_c", "completed", "2024-01-15T10:31:00Z", metadata={"duration_s": 42}))
    send(client, event("evt_p", "in-progress", "2024-01-15T10:30:10Z", metadata={"leg": "a"}))
    state = current(client)
    assert state["status_event_id"] == "evt_c"
    assert state["metadata"] == {"duration_s": 42}


def test_unknown_call_returns_404(client):
    assert client.get("/calls/nope").status_code == 404
    assert client.get("/call-events/nope").status_code == 404


def test_call_ids_containing_a_slash_can_be_read(client):
    send(client, event("evt_1", "ringing", "2024-01-15T10:30:05Z", call_id="team/42"))
    assert current(client, "team/42")["status"] == "ringing"
    assert len(history_of(client, "team/42")) == 1


def test_call_id_ending_in_events_is_read_as_a_call_not_event_history(client):
    send(client, event("evt_1", "completed", "2024-01-15T10:31:00Z", call_id="call_1"))
    send(client, event("evt_2", "ringing", "2024-01-15T10:30:05Z", call_id="call_1/events"))

    state = current(client, "call_1/events")
    assert state["call_id"] == "call_1/events"
    assert state["status"] == "ringing"
    assert [e["event_id"] for e in history_of(client, "call_1")] == ["evt_1"]
    assert [e["event_id"] for e in history_of(client, "call_1/events")] == ["evt_2"]


def test_timestamps_are_returned_in_utc(client):
    send(client, event("evt_1", "ringing", "2024-01-15T16:00:05+05:30"))
    assert current(client)["status_at"] == "2024-01-15T10:30:05Z"


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}
