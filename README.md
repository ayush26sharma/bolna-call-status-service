# Call status service

[![tests](https://github.com/ayush26sharma/bolna-call-status-service/actions/workflows/tests.yml/badge.svg)](https://github.com/ayush26sharma/bolna-call-status-service/actions/workflows/tests.yml)

Telephony providers send call-status webhooks that can arrive **duplicated** and **out of order**.
This service stores them and answers one question correctly: what state is this call in?

FastAPI, PostgreSQL 16, psycopg 3, plain SQL.

The full API, failure handling and test coverage are in [DESIGN.md](DESIGN.md).

## Run

```sh
docker compose up --build
```

The API is on http://localhost:8000 (interactive docs at `/docs`). `docker compose down -v` deletes
the data.

## Test

```sh
docker compose run --rm tests
```

77 tests run against a real Postgres. What they cover, and how to run them without Docker, is in [DESIGN.md](DESIGN.md#tests).

## Try it

`completed` arrives first, then a late `in-progress`, then a redelivery of `completed`:

```sh
curl -X POST localhost:8000/webhooks/call-status -H 'content-type: application/json' \
  -d '{"event_id": "evt_3", "call_id": "call_xyz", "status": "completed", "timestamp": "2024-01-15T10:30:00Z", "metadata": {"duration_s": 42}}'
# {"event_id":"evt_3","call_id":"call_xyz","result":"applied"}

curl -X POST localhost:8000/webhooks/call-status -H 'content-type: application/json' \
  -d '{"event_id": "evt_2", "call_id": "call_xyz", "status": "in-progress", "timestamp": "2024-01-15T10:29:20Z"}'
# {"event_id":"evt_2","call_id":"call_xyz","result":"stale"}

curl -X POST localhost:8000/webhooks/call-status -H 'content-type: application/json' \
  -d '{"event_id": "evt_3", "call_id": "call_xyz", "status": "completed", "timestamp": "2024-01-15T10:30:00Z", "metadata": {"duration_s": 42}}'
# {"event_id":"evt_3","call_id":"call_xyz","result":"duplicate"}

curl localhost:8000/calls/call_xyz
# {"call_id":"call_xyz","status":"completed","status_at":"2024-01-15T10:30:00Z","status_event_id":"evt_3",
#  "metadata":{"duration_s":42},"is_terminal":true,"terminal_conflict":false,"updated_at":"..."}

curl localhost:8000/call-events/call_xyz
# both events, ordered by the provider's timestamp, each with the time we received it
```

## API

`POST /webhooks/call-status` takes an event, `GET /calls/{call_id}` returns the call's current state,
`GET /call-events/{call_id}` lists its events, and `GET /health` checks the database. Status codes and
validation rules are in [DESIGN.md](DESIGN.md#api).

## How I handle duplicates

`event_id` is the primary key of `call_events`, and each event is stored with
`INSERT … ON CONFLICT (event_id) DO NOTHING RETURNING event_id`. Postgres decides what a duplicate
is, not application code, so two copies arriving at the same moment are safe: the second insert
waits for the first to commit, then sees the conflict.

- **A redelivery returns `200 duplicate` and changes nothing.** The event is already stored, so from
  the provider's side the delivery succeeded and it can stop.
- **A duplicate reports the same fact: the same call, status and time.** The time is compared as an
  instant, so `10:30:05Z` and `16:00:05+05:30` match. Metadata doesn't decide the state and may
  change between deliveries (a retry counter, say), so a redelivery that differs only in metadata is
  still a duplicate: the first copy is kept and the difference is logged.
- **An `event_id` reused for a different call, status or time returns 409, and the first event is
  kept.** An `event_id` names one fact. Overwriting it would let a buggy or forged delivery rewrite
  history, and acknowledging it with a 2xx would hide the problem. The conflict is also logged.

## How I handle ordering

Each status has a rank in the call lifecycle:

| Status | Rank |
|---|---|
| `initiated` | 1 |
| `ringing` | 2 |
| `in-progress` | 3 |
| `completed`, `failed` | 4 |

**A call's state is its event with the greatest `(rank, provider timestamp, event_id)`.**

- **Rank decides first.** A call only moves forward, while provider clocks can disagree. A late
  `in-progress` can never reopen a `completed` call, even if it was stamped a few seconds *after*
  `completed`.
- **The timestamp decides only within a rank,** where the lifecycle can't. In practice that means
  `completed` against `failed`: the later report wins, and the call is flagged
  `terminal_conflict: true`, because contradictory final events point at a provider problem.
- **`event_id` breaks exact ties,** so the order is total and the same events give the same state in
  any arrival order. IDs are compared with `COLLATE "C"`, byte by byte, so the result doesn't depend
  on the database's locale.
- **Late events are kept.** They are stored, reported as `stale`, and listed in `/call-events/{id}`.
- **One statement applies the rule.** It runs as a single conditional upsert in the same transaction as the event insert, so concurrent deliveries for a call can't overwrite each other ([DESIGN.md](DESIGN.md#concurrency-and-failures) has the SQL).

## Known gaps

- **No webhook signature verification.** Anyone who can reach the endpoint can post events.
- **Unknown statuses are rejected with 422.** Real providers also send statuses such as `busy` or
  `no-answer`, so such a call stays at its last known status. They need an agreed mapping to the
  lifecycle.
- **A final status can still switch between `completed` and `failed`.** `is_terminal` stays true, but
  a contradictory final event that wins the ordering rule replaces the status. The call is flagged
  `terminal_conflict`, but nothing alerts on it.
- **Metadata is first copy wins.** A redelivery that carries richer metadata (a final duration, say)
  is logged, not merged into the stored event.
- **No query timeouts.** A stopped database gives a 503 within about 5 seconds, but one that accepts
  connections and then stops answering holds requests until it recovers.
- **The schema is a SQL file applied at startup,** not versioned migrations.
- **`call_events` is never pruned or partitioned,** and the read endpoints have no authentication or
  pagination.

## One thing I'd do differently with more time

**Verify the provider's webhook signature (an HMAC over the raw body, plus a timestamp to stop
replays) before accepting any event.** The rule that stops a late event from reopening a finished
call also means a single forged `completed` would close a live call for good. That makes
authenticity the most important gap between this service and production.

## How AI was used

I used Claude (Anthropic) as a pair programmer. It helped me talk through the design, draft code,
tests and this README, and probe edge cases. I reviewed every change, ran everything locally, and
can explain each decision above.

## Time spent

About 4 hours total across design, prototyping, review, verification and this write-up. The gaps
above are written down instead of built.
