# Call status service

Telephony providers send call-status webhooks that can arrive **duplicated** and **out of order**.
This service stores them and answers one question correctly: what state is this call in?

FastAPI, PostgreSQL 16, psycopg 3, plain SQL.

## Run

```sh
docker compose up --build
```

The API is on http://localhost:8000 (interactive docs at `/docs`). Postgres is also published on
`127.0.0.1:5433` for running the tests locally. `docker compose down -v` deletes the data.

## Test

```sh
docker compose run --rm tests
```

This runs the suite in a container against the compose Postgres. Each test creates and drops its
own Postgres schema, so it never touches the service's tables and can run while the API is up.

To run the tests on your machine instead (Python 3.12):

```sh
docker compose up -d db
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://calls:calls@127.0.0.1:5433/calls .venv/bin/pytest
```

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
#  "is_terminal":true,"terminal_conflict":false,"updated_at":"..."}

curl localhost:8000/call-events/call_xyz
# both events, in the order they happened, each with the time we received it
```

## API

| Endpoint | Responses |
|---|---|
| `POST /webhooks/call-status` | **200** `{"event_id", "call_id", "result"}`, where `result` is `applied` (now the call's state), `stale` (stored, but the call was already further along) or `duplicate` (already stored; nothing changed). **409** the `event_id` was already received with a different payload. **422** invalid or unstorable payload. **503** database unavailable. |
| `GET /calls/{call_id}` | **200** `{call_id, status, status_at, status_event_id, is_terminal, terminal_conflict, updated_at}`. **404** unknown call. |
| `GET /call-events/{call_id}` | **200** every distinct event for the call, in the order they happened. **404** unknown call. |
| `GET /health` | **200** when the database is reachable, **503** otherwise. |

`status_at` is the provider's timestamp of the event that set the status. All times are returned in
UTC. Call IDs may contain `/` (state and event history live under separate `/calls/` and
`/call-events/` prefixes so slash-containing IDs such as `foo/events` never collide).

## How I handle duplicates

`event_id` is the primary key of `call_events`. Each event is stored with
`INSERT … ON CONFLICT (event_id) DO NOTHING RETURNING event_id`. Postgres decides what a duplicate is,
not application code:

- **A redelivery returns `200 duplicate` and changes nothing.** An error status would only make the
  provider retry again.
- **Concurrent copies are safe.** When two copies of an event arrive at the same moment, the second
  insert waits for the first to commit, then finds the conflict. There is no check-then-insert race.
- **The comparison is semantic.** A redelivery counts as a duplicate when it says the same thing. The
  timestamp is compared as an instant and the metadata as `jsonb`, so `10:30:05Z` and
  `16:00:05+05:30`, or the same metadata with its keys in another order, still match.
- **Reusing an `event_id` for different data returns 409, and the first event is kept.** This covers
  another status, another time or another call. An `event_id` names one fact: overwriting it would
  let a buggy or forged delivery rewrite history, and acknowledging it with a 2xx would hide the
  problem. The conflict is also logged.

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
- **The timestamp only breaks ties within a rank.** In practice that means `completed` against
  `failed`, and the later one wins. Such a call is flagged `terminal_conflict: true`, because
  contradictory final events point at a provider problem.
- **`event_id` breaks exact ties.** When two events share a rank and timestamp, the larger
  `event_id` wins. Because every event has a different key, the order is total, so the same set of
  events gives the same state in any arrival order. IDs are compared with `COLLATE "C"`, byte by
  byte, so the result doesn't depend on the database's locale.
- **Late events are kept.** They are stored, reported as `stale`, and listed in `/call-events/{id}`.

## Concurrency and failure handling

**No decision is made by reading a value into Python and writing it back.** The state is updated
with one statement:

```sql
INSERT INTO calls (...) VALUES (...)
ON CONFLICT (call_id) DO UPDATE SET ...
WHERE (EXCLUDED.status_rank, EXCLUDED.status_at, EXCLUDED.status_event_id COLLATE "C")
    > (calls.status_rank, calls.status_at, calls.status_event_id COLLATE "C")
```

`ON CONFLICT` locks the call's row, and Postgres checks the `WHERE` against the latest committed
version of it. Concurrent events for one call therefore can't overwrite each other. Two "first"
events for a new call can't both insert it either: one inserts and the other takes the update path.

**Storing the event and updating the call happen in one transaction**, and the response is sent
only after it commits. If the update failed after the event had been stored on its own, the
provider's retry would look like a duplicate and the call would never be updated.

Failures map to status codes that tell the provider what to do:

| Situation | Response | Why |
|---|---|---|
| Invalid payload, or a value Postgres can't store (e.g. NaN, a NUL character) | 422 | A retry can't succeed |
| `event_id` reused for different data | 409 | See duplicates above |
| Database down or unreachable | 503 | Nothing was stored, so the provider should retry |
| Anything unexpected | 500 | The provider retries, and duplicate handling makes retries safe |

The connection pool checks connections before use and reconnects quickly, so the first request
after a Postgres restart succeeds. If Postgres is down, requests fail with 503 after at most 5
seconds instead of hanging. The app keeps no state of its own, so several instances can run side
by side. Creating the schema at startup is guarded by an advisory lock.

## Data model

- **`call_events`.** Every distinct event's validated fields (`event_id`, `call_id`, `status`,
  `occurred_at`, `metadata`) plus `received_at`. It is append-only and is the source of truth:
  `calls` could be rebuilt from it.
- **`calls`.** One row per call, pointing at the winning event (with a foreign key). It copies that
  event's rank and timestamp so the `UPSERT` comparison above needs no join. Reads do a primary-key
  lookup on `calls` plus an indexed `EXISTS` check on `call_events` to compute `terminal_conflict`.

## Input validation

- `event_id` and `call_id` must be 1 to 255 characters (the same limit as the table) with no NUL.
  Other characters are allowed, since provider IDs often contain `+ / = @`.
- `status` must be one of the five statuses.
- `timestamp` must include a timezone: without one, two timestamps can't be compared safely.
- `metadata` is an optional JSON object; `null` is treated as `{}`. NaN and Infinity are rejected,
  since they aren't valid JSON and Postgres can't store them.
- Unknown top-level fields are ignored, so a provider adding a field doesn't break ingestion.

## Tests

73 tests run against a real Postgres. They cover:

- **Duplicates.** Redelivery; the same instant in another offset; reordered metadata; an `event_id`
  reused with a single changed field (`status`, `timestamp`, `metadata`, or `call_id`).
- **Ordering.** All 24 arrival orders of a call's four events; clock skew in both arrival orders;
  late lower statuses; multiple events of the same status at different timestamps; `completed` vs
  `failed` with different timestamps (against opposing `event_id` order) and with the same
  timestamp, each in both orders.
- **Concurrency.**
  - 120 shuffled deliveries (10 calls × 4 events × 3 copies) released at once from 16 threads.
  - 20 rounds of `completed` racing 30 earlier events on one call.
- **Atomicity and outages.** A forced failure of the state update rolls back the event insert so a
  retry applies cleanly; pool exhaustion returns `503` on `/webhooks/call-status` and `/health` and
  recovers on retry; failed startup schema setup closes the opened pool.
- **Input and routing.** Every `422` rejection above, unusual accepted inputs, and slash-containing
  `call_id`s (including IDs ending in `/events`).

As a check that the tests really guard the ordering rule, replacing the `WHERE` condition above
with `WHERE TRUE` (last write wins) causes 29 of the 73 tests to fail (every ordering and
concurrency test whose final delivery isn't already the winning event).

## Known gaps

- **No webhook signature verification.** Anyone who can reach the endpoint can post events.
- **Unknown statuses are rejected with 422.** Real providers also send statuses such as `busy` or
  `no-answer`, which the provider would keep retrying. They need an agreed mapping to the lifecycle.
- **`completed` vs `failed` is settled by timestamp.** It is flagged in the API, but nothing alerts on
  it.
- **The schema is a SQL file applied at startup,** not versioned migrations.
- **`call_events` is never pruned or partitioned,** and the read endpoints have no authentication or
  pagination.

## One thing I'd do differently with more time

**Verify the provider's webhook signature (an HMAC over the raw body, plus a timestamp to stop
replays) before accepting any event.** Final states are sticky by design: the rule that protects a
`completed` call from late events also means a single forged `completed` would close a live call
permanently. That makes authenticity the most important gap between this service and production.

## How AI was used

I used Claude (Anthropic) as a pair programmer. It helped me talk through the design, draft code,
tests and this README, and probe edge cases. I reviewed every change, ran everything locally, and
can explain each decision above.

## Time spent

About 4 hours total across design, prototyping, review, verification, and this write-up (the core
service was committed in focused logical slices once the design settled, followed by review and
mutation-test hardening). The gaps above are written down instead of built.
