"""The work. Both the sync and the async path call ``derive``; nothing else computes."""

import hashlib
import hmac
import json
import os
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor

from callbacks.core.config import get_settings


def derive(text: str, salt: str, iterations: int) -> str:
    """Returns the PBKDF2-HMAC-SHA256 key for the input, as hex (RFC 8018).

    The same input always gives the same output, so running a job twice is
    safe. The call releases the GIL, so threads use every CPU core.
    """
    return hashlib.pbkdf2_hmac("sha256", text.encode(), salt.encode(), iterations).hex()


def input_hmac(text: str, salt: str, iterations: int, callback_url: str | None) -> bytes:
    """Returns a keyed hash of the whole input.

    It identifies an input after the text itself has been cleared, and it's
    what an idempotency key is compared against. The fields are hashed as a
    JSON array: JSON escapes the fields, so two different inputs can't produce
    the same message, which joining them with a separator character can.
    """
    key = get_settings().input_hmac_key.encode()
    message = json.dumps([text, salt, iterations, callback_url], separators=(",", ":")).encode()
    return hmac.new(key, message, hashlib.sha256).digest()


def worker_count() -> int:
    return get_settings().work_threads or os.cpu_count() or 4


def create_executor() -> Executor:
    """Returns the pool that runs ``derive``: threads by default, or processes."""
    if get_settings().work_executor == "process":
        return ProcessPoolExecutor(max_workers=worker_count())
    return ThreadPoolExecutor(max_workers=worker_count(), thread_name_prefix="work")
