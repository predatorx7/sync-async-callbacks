"""Callback receiver for load tests.

Verifies Standard Webhooks signatures, records when each callback arrives, and
can misbehave on demand so you can watch the sender's retry logic.

The receiver knows the webhook secrets in the WEBHOOK_SECRETS environment
variable (comma-separated, can be empty), plus every secret that you add
while it runs with POST /admin/secrets. A restart forgets the added ones.
"""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import random
import time
from pathlib import Path
from typing import Any

from aiohttp import web

MAX_TIMESTAMP_SKEW_S = 300
SLOW_DELAY_S = 15.0  # Longer than the sender's 10 s timeout.
MODES = ("ok", "fail", "slow", "flaky")


class State:
    """Counters and the failure mode. One process, so plain attributes suffice."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.received = 0
        self.duplicates = 0
        self.bad_signature = 0
        self.seen: set[str] = set()

    def reset(self) -> None:
        self.received = 0
        self.duplicates = 0
        self.bad_signature = 0
        self.seen.clear()


def load_keys(raw: str) -> list[bytes]:
    """Decode `whsec_...` values into HMAC keys."""
    keys: list[bytes] = []
    for item in raw.split(","):
        item = item.strip()
        if item:
            keys.append(base64.b64decode(item.removeprefix("whsec_"), validate=True))
    return keys


def signature_ok(
    keys: list[bytes], msg_id: str, timestamp: str, signature: str, body: bytes
) -> bool:
    """Check the timestamp window, then the signature against every key."""
    try:
        if abs(time.time() - int(timestamp)) > MAX_TIMESTAMP_SKEW_S:
            return False
    except ValueError:
        return False
    signed = f"{msg_id}.{timestamp}.".encode() + body
    given_sigs = [part.removeprefix("v1,") for part in signature.split() if part.startswith("v1,")]
    for key in keys:
        expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        if any(hmac.compare_digest(expected, given) for given in given_sigs):
            return True
    return False


def parse_body(body: bytes) -> dict[str, Any]:
    """Return the JSON object in `body`, or an empty dict if it is not one."""
    try:
        parsed = json.loads(body)
    except (ValueError, binascii.Error):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def append_line(path: Path, record: dict[str, Any]) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(record) + "\n")


async def handle_callback(request: web.Request) -> web.Response:
    received_at = time.time()
    state: State = request.app["state"]
    if state.mode == "fail" or (state.mode == "flaky" and random.random() < 0.5):
        return web.Response(status=503, headers={"Retry-After": "1"})
    if state.mode == "slow":
        await asyncio.sleep(SLOW_DELAY_S)

    body = await request.read()
    msg_id = request.headers.get("webhook-id", "")
    signature = request.headers.get("webhook-signature", "")
    ok = signature_ok(
        request.app["keys"],
        msg_id,
        request.headers.get("webhook-timestamp", ""),
        signature,
        body,
    )
    payload = parse_body(body)
    state.received += 1
    duplicate = ok and msg_id in state.seen
    if ok:
        state.seen.add(msg_id)
    else:
        state.bad_signature += 1
    if duplicate:
        state.duplicates += 1
    append_line(
        request.app["results_file"],
        {
            "id": msg_id,
            "received_at": received_at,
            "created_at": payload.get("created_at"),
            "finished_at": payload.get("finished_at"),
            "status": payload.get("status"),
            "duplicate": duplicate,
            "signature_ok": ok,
            # Two while the sender rotates its secret, otherwise one.
            "signatures": len(signature.split()),
        },
    )
    return web.Response(status=204 if ok else 401)


async def handle_mode(request: web.Request) -> web.Response:
    try:
        mode = (await request.json()).get("mode")
    except (ValueError, AttributeError):
        mode = None
    if mode not in MODES:
        return web.json_response({"error": f"mode must be one of {list(MODES)}"}, status=400)
    request.app["state"].mode = mode
    return web.json_response({"mode": mode})


async def handle_add_secret(request: web.Request) -> web.Response:
    """Add one webhook secret. Callbacks signed with it verify from now on."""
    try:
        added = load_keys((await request.json())["secret"])
    except (ValueError, KeyError, TypeError, AttributeError):
        added = []
    if len(added) != 1 or not added[0]:
        error = 'send {"secret": "whsec_<base64>"}'
        return web.json_response({"error": error}, status=400)
    keys: list[bytes] = request.app["keys"]
    if added[0] not in keys:
        keys.append(added[0])
    return web.json_response({"secrets": len(keys)})


async def handle_stats(request: web.Request) -> web.Response:
    state: State = request.app["state"]
    return web.json_response(
        {
            "mode": state.mode,
            "received": state.received,
            "unique": len(state.seen),
            "duplicates": state.duplicates,
            "bad_signature": state.bad_signature,
        }
    )


async def handle_reset(request: web.Request) -> web.Response:
    """Clear the counters and the results file. The secrets stay."""
    request.app["state"].reset()
    request.app["results_file"].write_text("")
    return web.json_response({"reset": True})


def make_app() -> web.Application:
    app = web.Application()
    app["state"] = State()
    app["keys"] = load_keys(os.environ.get("WEBHOOK_SECRETS", ""))
    results_file = Path(os.environ.get("RESULTS_FILE", "/results/callbacks.jsonl"))
    results_file.parent.mkdir(parents=True, exist_ok=True)
    results_file.touch()
    app["results_file"] = results_file
    app.add_routes(
        [
            web.post("/cb", handle_callback),
            web.post("/admin/mode", handle_mode),
            web.post("/admin/secrets", handle_add_secret),
            web.get("/admin/stats", handle_stats),
            web.post("/admin/reset", handle_reset),
        ]
    )
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "9000")))
