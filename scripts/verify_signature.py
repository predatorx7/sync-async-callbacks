#!/usr/bin/env python3
"""Checks the signature of the last callback that callback_receiver.py saved.

A callback is signed in the Standard Webhooks format: the signature is
HMAC-SHA256 over "<webhook-id>.<webhook-timestamp>.<body>", keyed with the
caller's webhook secret, and sent base64-encoded after "v1,".
"""

import base64
import hashlib
import hmac
import json
import sys
import time
from pathlib import Path

CLIENT = Path(__file__).resolve().parent.parent / "client"
MAX_AGE_S = 300


def webhook_secret() -> str:
    for line in (CLIENT / ".env").read_text().splitlines():
        if line.startswith("WEBHOOK_SECRET="):
            return line.split("=", 1)[1]
    sys.exit("client/.env has no WEBHOOK_SECRET. Run client/signup.sh first.")


def main() -> None:
    callback = json.loads((CLIENT / ".callback.json").read_text())
    headers, body = callback["headers"], callback["body"]

    key = base64.b64decode(webhook_secret().removeprefix("whsec_"))
    signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.{body}".encode()
    expected = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()

    # The header can carry two signatures while a secret is being rotated.
    sent = headers["webhook-signature"].split()
    signature_ok = any(hmac.compare_digest(expected, signature) for signature in sent)
    fresh = abs(time.time() - int(headers["webhook-timestamp"])) <= MAX_AGE_S

    print(f"Request ID:       {headers['webhook-id']}")
    print(f"Signature sent:   {headers['webhook-signature']}")
    print(f"Signature we got: {expected}")
    print(f"Signature valid:  {signature_ok}")
    print(f"Timestamp fresh:  {fresh} (within {MAX_AGE_S} seconds)")
    print(f"Body:             {body}")
    sys.exit(0 if signature_ok and fresh else 1)


if __name__ == "__main__":
    main()
