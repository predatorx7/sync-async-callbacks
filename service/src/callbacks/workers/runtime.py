"""Process plumbing that both workers share: identity, signals, and sleeping."""

import asyncio
import contextlib
import os
import signal
import socket
from collections.abc import Awaitable, Callable

from callbacks.core.db import DatabaseError

WRITE_ATTEMPTS = 3
WRITE_RETRY_SLEEP_S = 0.2


def worker_owner() -> str:
    """Returns the id this process writes on the leases it holds."""
    return f"{socket.gethostname()}:{os.getpid()}"


def stop_on_signals() -> asyncio.Event:
    """Returns an event that SIGTERM or SIGINT sets, for a graceful shutdown."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    return stop


async def sleep_until_stop(stop: asyncio.Event, seconds: float) -> None:
    """Sleeps, but wakes at once when ``stop`` is set."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def retry_write[T](write: Callable[[], Awaitable[T]]) -> T:
    """Runs a database write that saves finished work, and retries it if it fails.

    The work is already done when this runs. Giving up on the first busy pool
    or dropped connection would throw the result away and repeat the work, or
    the callback, a lease later. The writes this is used for check the row's
    state first, so a retry after a write that did go through changes nothing.

    Raises:
        sqlalchemy.exc.DBAPIError, sqlalchemy.exc.TimeoutError: The last attempt failed too.
    """
    for _ in range(WRITE_ATTEMPTS - 1):
        try:
            return await write()
        except DatabaseError:
            await asyncio.sleep(WRITE_RETRY_SLEEP_S)
    return await write()


def required[T](value: T | None, what: str) -> T:
    """Returns a column value that the queue's own rules say is set.

    The schema lets these columns be null, because they're empty in other
    states of the row, so the generated types say they can be. A claimed job
    always has its text, and a callback always has a URL.

    Raises:
        LookupError: The value is missing.
    """
    if value is None:
        raise LookupError(f"A claimed row has no {what}.")
    return value
