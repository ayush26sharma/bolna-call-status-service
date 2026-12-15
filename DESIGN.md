# Design notes

The details behind the [README](README.md): what the tests cover, the full API, and how concurrency and failures are handled.

## Tests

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
