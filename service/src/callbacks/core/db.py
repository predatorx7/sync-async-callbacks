"""The Postgres engine, shared by the API and the workers.

Every statement the service runs is a method of a generated class in
``callbacks.queries``, called on a connection from ``connect``:

    async with connect(engine) as conn:
        key = await api_keys.AsyncQuerier(conn).get_active_api_key(key_hash=key_hash)

sqlc generates those classes from the SQL in ``db/queries``. See ``sqlc.yaml``.
"""

from collections.abc import AsyncIterator, Sequence
from enum import StrEnum
from typing import Any

import psycopg
from psycopg.types.enum import EnumInfo, register_enum
from sqlalchemy import Executable, Row, event, exc, make_url
from sqlalchemy.engine.interfaces import CoreExecuteOptionsParameter
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from callbacks.core.config import get_settings
from callbacks.core.telemetry import telemetry_enabled, trace_statements
from callbacks.queries import models

# Every error that a statement or a wait for a connection can raise because of
# the database: a failed statement, a lost or refused connection, and a pool
# whose connections are all in use.
DatabaseError = (exc.DBAPIError, exc.TimeoutError)

# The part of DatabaseError that says the database is busy or unreachable, and
# not that a statement is wrong. The API answers these with a 503.
DatabaseUnavailableError = (exc.OperationalError, exc.TimeoutError)

# psycopg waits this long for a new connection to open. It's the lowest value
# that libpq and psycopg accept.
_CONNECT_TIMEOUT_S = 2

_ENUMS: dict[str, type[StrEnum]] = {
    "request_mode": models.RequestMode,
    "request_status": models.RequestStatus,
    "delivery_status": models.DeliveryStatus,
}


class _Connection(AsyncConnection):
    """A connection whose ``stream`` returns rows that are already fetched.

    The generated code reads a query that returns many rows with ``stream``.
    SQLAlchemy runs a stream on a server-side cursor, and Postgres allows one
    only inside a transaction: the claim of a batch of jobs would cost five
    round trips (begin, declare, fetch, close, commit) where it needs one.
    Every such query here returns a bounded number of rows, so this class
    fetches them all in the one round trip of ``execute``.

    SQLAlchemy declares ``stream`` as a context manager that can also be
    awaited. The generated code only awaits it and iterates over the result,
    which is all this override supports.
    """

    async def stream(  # pyright: ignore[reportIncompatibleMethodOverride]
        self,
        statement: Executable,
        parameters: Any = None,
        *,
        execution_options: CoreExecuteOptionsParameter | None = None,
    ) -> AsyncIterator[Row[Any]]:
        result = await self.execute(statement, parameters, execution_options=execution_options)
        return _each(result.all())


async def _each(rows: Sequence[Row[Any]]) -> AsyncIterator[Row[Any]]:
    for row in rows:
        yield row


def create_engine(max_size: int | None = None) -> AsyncEngine:
    """Returns the engine. It opens its first connection on first use.

    The pool is bounded, and a caller waits only a short time for a
    connection. A busy database turns into a fast error, not a pile-up.
    Connections are in autocommit mode: a statement is one round trip, and
    nothing here opens a transaction.
    """
    settings = get_settings()
    engine = create_async_engine(
        make_url(settings.database_url).set(drivername="postgresql+psycopg"),
        isolation_level="AUTOCOMMIT",
        pool_size=max_size or settings.db_pool_max,
        max_overflow=0,
        pool_timeout=settings.db_pool_wait_s,
        pool_recycle=3600,
        connect_args={"connect_timeout": _CONNECT_TIMEOUT_S},
    )
    event.listen(engine.sync_engine, "connect", _on_connect)
    if telemetry_enabled():
        trace_statements(engine)
    return engine


def connect(engine: AsyncEngine) -> AsyncConnection:
    """Returns a context manager that takes a connection from the pool.

    Raises:
        sqlalchemy.exc.TimeoutError: No connection was free within ``db_pool_wait_s``.
        sqlalchemy.exc.OperationalError: The database refused the connection
            or can't be reached.
    """
    return _Connection(engine)


def _on_connect(dbapi_connection: Any, _record: object) -> None:
    dbapi_connection.run_async(_register_enums)


async def _register_enums(connection: psycopg.AsyncConnection[Any]) -> None:
    """Makes a new connection read and write the enum columns as the generated enum classes.

    Without this, psycopg returns an enum value as a plain string, and the
    type that the generated code declares for the column would be wrong.
    """
    for name, python_enum in _ENUMS.items():
        info = await EnumInfo.fetch(connection, name)
        if info is None:
            raise LookupError(f"The database has no enum type named {name}.")
        # psycopg matches by member name unless told the labels, which are the values.
        labels = {member: member.value for member in python_enum}
        register_enum(info, connection, python_enum, mapping=labels)
