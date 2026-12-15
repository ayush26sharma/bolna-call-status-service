"""HTTP layer: routes, status codes and application setup."""

import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request
from psycopg_pool import ConnectionPool

from app.db import apply_schema, make_pool

router = APIRouter()


def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


Pool = Annotated[ConnectionPool, Depends(get_pool)]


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
