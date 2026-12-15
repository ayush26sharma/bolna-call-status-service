"""Input handling.

Malformed or unstorable payloads get 422 and are never stored. Unusual but valid ones are
accepted, because a provider would retry a rejected webhook forever.
"""

import json

import pytest

WEBHOOK = "/webhooks/call-status"
VALID = {
    "event_id": "evt_1",
    "call_id": "call_1",
    "status": "ringing",
    "timestamp": "2024-01-15T10:30:05Z",
    "metadata": {},
}


def without(field):
    return {key: value for key, value in VALID.items() if key != field}


def post_raw(client, body):
    # json.dumps writes NaN and Infinity as bare tokens, just as a misbehaving sender would.
    return client.post(WEBHOOK, content=json.dumps(body), headers={"content-type": "application/json"})


def stored_events(db):
    return db.execute("SELECT count(*) FROM call_events").fetchone()[0]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(without("event_id"), id="missing event_id"),
        pytest.param(without("timestamp"), id="missing timestamp"),
        pytest.param({**VALID, "event_id": ""}, id="empty event_id"),
        pytest.param({**VALID, "call_id": "c" * 256}, id="call_id longer than 255"),
        pytest.param({**VALID, "event_id": "evt\u00001"}, id="NUL in event_id"),
        pytest.param({**VALID, "status": "busy"}, id="unknown status"),
        pytest.param({**VALID, "status": "Completed"}, id="status in another case"),
        pytest.param({**VALID, "timestamp": "2024-01-15T10:30:05"}, id="timestamp without timezone"),
        pytest.param({**VALID, "timestamp": "yesterday"}, id="not a timestamp"),
        pytest.param({**VALID, "metadata": ["a"]}, id="metadata not an object"),
        pytest.param({**VALID, "metadata": {"note": "a\u0000b"}}, id="NUL in metadata"),
        pytest.param({**VALID, "metadata": {"score": float("nan")}}, id="NaN in metadata"),
        pytest.param({**VALID, "metadata": {"x": [{"y": float("inf")}]}}, id="Infinity in nested metadata"),
        pytest.param({**VALID, "metadata": {"x": "\ud800"}}, id="lone surrogate in metadata"),
        pytest.param({**VALID, "timestamp": "9999-12-31T23:00:00-05:00"}, id="UTC time after year 9999"),
        pytest.param({**VALID, "timestamp": "0001-01-01T00:30:00+01:00"}, id="UTC time before year 1"),
    ],
)
def test_invalid_payload_is_rejected_and_not_stored(client, db, body):
    response = post_raw(client, body)
    assert response.status_code == 422, response.text
    assert stored_events(db) == 0


def test_malformed_json_is_rejected(client, db):
    response = client.post(WEBHOOK, content=b"{not json", headers={"content-type": "application/json"})
    assert response.status_code == 422
    assert stored_events(db) == 0


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(without("metadata"), id="metadata omitted"),
        pytest.param({**VALID, "metadata": None}, id="metadata null"),
        pytest.param({**VALID, "provider": "acme", "sequence": 3}, id="unknown top-level fields"),
        pytest.param({**VALID, "event_id": "evt+/=@1", "call_id": "CA9f2+k=/x@y"}, id="IDs with + / = @"),
        pytest.param({**VALID, "event_id": "e" * 255, "call_id": "c" * 255}, id="255-character IDs"),
    ],
)
def test_unusual_but_valid_payload_is_accepted(client, db, body):
    response = post_raw(client, body)
    assert response.status_code == 200, response.text
    assert stored_events(db) == 1
