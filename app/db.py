"""Database connection pool."""

from psycopg_pool import ConnectionPool


def make_pool(database_url: str) -> ConnectionPool:
    return ConnectionPool(
        database_url,
        min_size=1,
        max_size=10,
        # Give up quickly when Postgres is unreachable, so the caller gets a 503 instead of hanging.
        timeout=5,
        # Test each connection before handing it out, so a Postgres restart doesn't fail requests.
        check=ConnectionPool.check_connection,
        kwargs={"connect_timeout": 5},
        open=False,
    )
