"""Callback signatures (Standard Webhooks)."""

import base64
import hashlib
import hmac

import pytest

from callbacks.core.signing import sign, verify

KEY = b"demo-secret-one"
SECRET = "whsec_" + base64.b64encode(KEY).decode()
MESSAGE_ID = "0193e0a8-7c1e-7b7a-9d4e-1f2a3b4c5d6e"
TIMESTAMP = 1766400000
BODY = b'{"id":"0193e0a8-7c1e-7b7a-9d4e-1f2a3b4c5d6e","status":"succeeded"}'


def test_signature_matches_an_independent_computation() -> None:
    signed = MESSAGE_ID.encode() + b"." + str(TIMESTAMP).encode() + b"." + BODY
    expected = base64.b64encode(hmac.new(KEY, signed, hashlib.sha256).digest()).decode()
    assert sign(SECRET, MESSAGE_ID, TIMESTAMP, BODY) == f"v1,{expected}"


def test_signature_round_trip() -> None:
    signature = sign(SECRET, MESSAGE_ID, TIMESTAMP, BODY)
    assert verify(SECRET, MESSAGE_ID, TIMESTAMP, BODY, signature)
    # A header can carry several signatures while a secret is rotated.
    assert verify(SECRET, MESSAGE_ID, TIMESTAMP, BODY, f"v1,AAAA {signature}")


@pytest.mark.parametrize(
    ("message_id", "timestamp", "body", "secret"),
    [
        ("another-id", TIMESTAMP, BODY, SECRET),
        (MESSAGE_ID, TIMESTAMP + 1, BODY, SECRET),
        (MESSAGE_ID, TIMESTAMP, BODY + b" ", SECRET),
        (MESSAGE_ID, TIMESTAMP, BODY, "whsec_" + base64.b64encode(b"another-key").decode()),
    ],
)
def test_any_change_fails_verification(
    message_id: str, timestamp: int, body: bytes, secret: str
) -> None:
    signature = sign(SECRET, MESSAGE_ID, TIMESTAMP, BODY)
    assert not verify(secret, message_id, timestamp, body, signature)
