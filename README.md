# Call status service

[![tests](https://github.com/ayush26sharma/bolna-call-status-service/actions/workflows/tests.yml/badge.svg)](https://github.com/ayush26sharma/bolna-call-status-service/actions/workflows/tests.yml)

Telephony providers send call-status webhooks that can arrive **duplicated** and **out of order**.
This service stores them and answers one question correctly: what state is this call in?

FastAPI, PostgreSQL 16, psycopg 3, plain SQL.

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

77 tests run against a real Postgres, each in its own schema, so they can run while the API is up.
They cover redeliveries (including concurrent copies), all 24 arrival orders of a call's four events,
clock skew, `completed` vs `failed`, 120 shuffled deliveries released at once from 16 threads, a
failure mid-transaction, an exhausted connection pool, and every validation rule. Replacing the
ordering `WHERE` (see below) with `WHERE TRUE` makes 30 of them fail, so they really guard the rule.
GitHub Actions runs the same command, then starts the service and checks `/health`, on every push to
`main` and every pull request.

To run them on your machine instead (Python 3.12), against the compose Postgres on `127.0.0.1:5433`:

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
#  "metadata":{"duration_s":42},"is_terminal":true,"terminal_conflict":false,"updated_at":"..."}

curl localhost:8000/call-events/call_xyz
# both events, ordered by the provider's timestamp, each with the time we received it
```

## API

| Endpoint | Responses |
|---|---|
| `POST /webhooks/call-status` | **200** `{"event_id", "call_id", "result"}`, where `result` is `applied` (now the call's state), `stale` (stored, but the call was already further along) or `duplicate` (already stored; nothing changed). **409** the `event_id` was already received for a different call, status or time. **422** invalid or unstorable payload. **503** database unavailable. |
| `GET /calls/{call_id}` | **200** `{call_id, status, status_at, status_event_id, metadata, is_terminal, terminal_conflict, updated_at}`. **404** unknown call. |
| `GET /call-events/{call_id}` | **200** every distinct event for the call, ordered by the provider's timestamp. **404** unknown call. |
| `GET /health` | **200** when the database is reachable, **503** otherwise. |

`status_at`, `status_event_id` and `metadata` describe the event that set the status. Times are
returned in UTC. Call IDs may contain `/`, which is why state and history live under separate
prefixes.

Invalid payloads get 422 and are never stored. That includes a timestamp without a timezone, which
can't be compared safely, one outside years 1 to 9999 in UTC, and values Postgres can't store, such
as NaN or a NUL character. `metadata` is optional, and unknown top-level fields are ignored, so a
provider adding a field doesn't break ingestion.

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

## Concurrency and failures

**No decision is made by reading a value into Python and writing it back.** Each call has one row in
`calls` that points at its winning event in the append-only `call_events` log, and that row is
updated with one statement:

```sql
INSERT INTO calls (...) VALUES (...)
ON CONFLICT (call_id) DO UPDATE SET ...
WHERE (EXCLUDED.status_rank, EXCLUDED.status_at, EXCLUDED.status_event_id COLLATE "C")
    > (calls.status_rank, calls.status_at, calls.status_event_id COLLATE "C")
```

`ON CONFLICT` locks the call's row, and Postgres checks the `WHERE` against its latest committed
version. Concurrent events for one call therefore can't overwrite each other, and two "first" events
can't both insert it. Computing the state on every read from `call_events` would also be correct;
the `calls` row makes the state a primary-key lookup instead of a sort over the call's events
(only `terminal_conflict` still checks them).

**Storing the event and updating the call happen in one transaction**, and the response is sent
only after it commits. If the update failed after the event had been stored on its own, the
provider's retry would look like a duplicate and the call would never be updated.

Status codes tell the provider what to do. A 2xx means the event is stored, now or earlier, so it can
stop. A 409 or 422 means this delivery can never be stored as sent, so a retry can't help. A 503
means the event may not have been stored (the connection can drop during the commit), so it should
retry, as it should after any unexpected 500; duplicate handling makes retries safe. This assumes
the provider treats 4xx as final. One that retries every non-2xx would resend a 409 or 422 until it
gives up, and each attempt would show up in the logs.

If Postgres is stopped, requests get a 503 after about 5 seconds instead of hanging. The pool checks
connections before use and reconnects, so once Postgres accepts connections again, the next request
succeeds without restarting the app. The app keeps no state of its own, so several instances can run
side by side; creating the schema at startup is guarded by an advisory lock.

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
