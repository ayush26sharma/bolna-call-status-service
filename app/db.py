"""Database connection pool and schema setup."""

from pathlib import Path

from psycopg_pool import ConnectionPool

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()

# Any fixed number works: every process that creates the schema takes the same lock.
SCHEMA_LOCK = 7301142


def make_pool(database_url: str) -> ConnectionPool:
    return ConnectionPool(
        database_url,
        min_size=1,
        max_size=10,
        # Give up quickly when Postgres is unreachable, so the caller gets a 503 instead of hanging.
        timeout=5,
        # Test each connection before handing it out, so a Postgres restart doesn't fail requests.
        check=ConnectionPool.check_connection,
        # Stop a failing reconnect loop after 5 s instead of the default 5 min. Its exponential
        # backoff could otherwise make the pool wait long after Postgres is back, while new
        # requests trigger a fresh connection attempt straight away.
        reconnect_timeout=5,
        kwargs={"connect_timeout": 5},
        open=False,
    )


def apply_schema(pool: ConnectionPool) -> None:
    """Create the tables if they don't exist yet.

    The advisory lock stops two app instances that start together from running the DDL at the
    same time. It is released when the transaction commits.
    """
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
        conn.execute(SCHEMA)
