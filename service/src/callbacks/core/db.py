"""The Postgres connection pool, shared by the API and the workers."""

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from callbacks.core.config import get_settings


def create_pool(max_size: int | None = None) -> AsyncConnectionPool:
    """Returns a closed pool. Call ``await pool.open()`` before use.

    The pool is bounded, and a caller waits only a short time for a
    connection. A busy database turns into a fast error, not a pile-up.
    """
    settings = get_settings()
    return AsyncConnectionPool(
        settings.database_url,
        min_size=1,
        max_size=max_size or settings.db_pool_max,
        timeout=settings.db_pool_wait_s,
        kwargs={"row_factory": dict_row, "autocommit": True},
        open=False,
    )
