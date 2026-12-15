"""HTTP layer: routes, status codes and application setup."""

import logging
import os
from contextlib import asynccontextmanager
from typing import Annotated

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import ConnectionPool

from app import service
from app.db import apply_schema, make_pool
from app.models import CallEvent, CallState, Outcome, WebhookAck, WebhookEvent

log = logging.getLogger(__name__)
router = APIRouter()


def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


Pool = Annotated[ConnectionPool, Depends(get_pool)]


@router.post(
    "/webhooks/call-status",
    responses={
        409: {"description": "event_id already received for a different call, status or time"}
    },
)
def receive_call_status(event: WebhookEvent, pool: Pool) -> WebhookAck:
    """Record one call-status event.

    Safe to retry: a redelivery of the same event returns 200 and changes nothing, so the
    provider stops retrying.
    """
    outcome = service.ingest(pool, event)
    if outcome is Outcome.CONFLICT:
        raise HTTPException(
            409,
            "event_id was already received for a different call, status or time; "
            "the first one is kept",
        )
    return WebhookAck(event_id=event.event_id, call_id=event.call_id, result=outcome)


# {call_id:path} lets call IDs that contain "/" be read back. State and event history live
# under separate prefixes so a call_id ending in "/events" never collides with history reads.
@router.get("/calls/{call_id:path}", responses={404: {"description": "Unknown call"}})
def read_call(call_id: str, pool: Pool) -> CallState:
    """The call's current state."""
    call = service.get_call(pool, call_id)
    if call is None:
        raise HTTPException(404, "call not found")
    return call


@router.get("/call-events/{call_id:path}", responses={404: {"description": "Unknown call"}})
def read_call_events(call_id: str, pool: Pool) -> list[CallEvent]:
    """Every distinct event received for the call, in the order they happened."""
    events = service.get_events(pool, call_id)
    if not events:
        raise HTTPException(404, "call not found")
    return events


@router.get("/health")
def health(pool: Pool) -> dict[str, str]:
    """200 when the service can reach Postgres."""
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


async def invalid_request(request: Request, exc: Exception) -> JSONResponse:
    # FastAPI's default 422 echoes the rejected input back. That fails for NaN, which JSON can't
    # represent, so report only where and why the payload is invalid.
    assert isinstance(exc, RequestValidationError)
    errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse({"detail": errors}, 422)


async def unstorable_value(request: Request, exc: Exception) -> JSONResponse:
    # Valid JSON that Postgres can't store: a NUL character or an unpaired surrogate inside
    # metadata. Retrying can't help, so this is the client's error (422). Only these two errors
    # are mapped: any other data error would be our bug, and it stays a 500 so the provider keeps
    # retrying until it is fixed.
    return JSONResponse({"detail": "the event contains a value that cannot be stored"}, 422)


async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
    # Postgres is down or unreachable, including a pool timeout. The event may not have been
    # stored (the connection can drop during the commit), so the provider must retry: 503, never
    # a 2xx. If it was stored, the retry is a duplicate.
    log.error("database unavailable: %s", exc)
    return JSONResponse({"detail": "database unavailable, retry later"}, 503)


def create_app(database_url: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        url = database_url or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL is not set")
        pool = make_pool(url)
        pool.open(wait=True, timeout=30)
        try:
            apply_schema(pool)
            app.state.pool = pool
            yield
        finally:
            pool.close()

    app = FastAPI(title="Call status service", lifespan=lifespan)
    app.include_router(router)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(psycopg.errors.UntranslatableCharacter, unstorable_value)
    app.add_exception_handler(psycopg.errors.InvalidTextRepresentation, unstorable_value)
    app.add_exception_handler(psycopg.OperationalError, database_unavailable)
    return app


app = create_app()
