"""HTTP layer: routes, status codes and application setup."""

import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from psycopg_pool import ConnectionPool

from app import service
from app.db import apply_schema, make_pool
from app.models import CallEvent, CallState, Outcome, WebhookAck, WebhookEvent

router = APIRouter()


def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


Pool = Annotated[ConnectionPool, Depends(get_pool)]


@router.post(
    "/webhooks/call-status",
    responses={409: {"description": "event_id already received with a different payload"}},
)
def receive_call_status(event: WebhookEvent, pool: Pool) -> WebhookAck:
    """Record one call-status event.

    Safe to retry: a redelivery of the same event returns 200 and changes nothing, so the
    provider stops retrying.
    """
    outcome = service.ingest(pool, event)
    if outcome is Outcome.CONFLICT:
        raise HTTPException(
            409, "event_id was already received with a different payload; the first one is kept"
        )
    return WebhookAck(event_id=event.event_id, call_id=event.call_id, result=outcome)


# {call_id:path} lets call IDs that contain "/" be read back. The /events route is declared
# first, because the plain route would otherwise match ".../events" as part of the call ID.
@router.get("/calls/{call_id:path}/events", responses={404: {"description": "Unknown call"}})
def read_call_events(call_id: str, pool: Pool) -> list[CallEvent]:
    """Every distinct event received for the call, in the order they happened."""
    events = service.get_events(pool, call_id)
    if not events:
        raise HTTPException(404, "call not found")
    return events


@router.get("/calls/{call_id:path}", responses={404: {"description": "Unknown call"}})
def read_call(call_id: str, pool: Pool) -> CallState:
    """The call's current state."""
    call = service.get_call(pool, call_id)
    if call is None:
        raise HTTPException(404, "call not found")
    return call


@router.get("/health")
def health(pool: Pool) -> dict[str, str]:
    """200 when the service can reach Postgres."""
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


def create_app(database_url: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        url = database_url or os.environ.get("DATABASE_URL")
        if not url:
            raise RuntimeError("DATABASE_URL is not set")
        pool = make_pool(url)
        pool.open(wait=True, timeout=30)
        apply_schema(pool)
        app.state.pool = pool
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(title="Call status service", lifespan=lifespan)
    app.include_router(router)
    return app


app = create_app()
