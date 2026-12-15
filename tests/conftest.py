"""Test fixtures.

The tests run against a real Postgres (TEST_DATABASE_URL): the guarantees under test come from
its constraints and locks, which a fake or SQLite would not reproduce. Each test gets its own
empty schema, so tests can't affect each other or the service's own tables.
"""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg_pool import ConnectionPool

from app.db import apply_schema, make_pool
from app.main import create_app


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL is not set (see README)", pytrace=False)
    return url


@pytest.fixture
def scoped_url(database_url: str) -> Iterator[str]:
    """A connection string whose search_path is a fresh schema, dropped after the test."""
    schema = sql.Identifier(f"test_{uuid.uuid4().hex}")
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            yield make_conninfo(database_url, options=f"-c search_path={schema.as_string(admin)}")
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


@pytest.fixture
def client(scoped_url: str) -> Iterator[TestClient]:
    # Entering the TestClient runs the app's startup: it opens the pool and creates the tables.
    with TestClient(create_app(scoped_url)) as test_client:
        yield test_client


@pytest.fixture
def pool(scoped_url: str) -> Iterator[ConnectionPool]:
    """For tests that call the service layer directly, e.g. from many threads at once."""
    pool = make_pool(scoped_url)
    pool.open(wait=True)
    apply_schema(pool)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def db(scoped_url: str) -> Iterator[psycopg.Connection]:
    """A separate connection for looking at the tables directly."""
    with psycopg.connect(scoped_url, autocommit=True) as conn:
        yield conn
