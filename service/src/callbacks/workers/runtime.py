"""Process plumbing that both workers share: identity, signals, and sleeping."""

import asyncio
import contextlib
import os
import signal
import socket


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
