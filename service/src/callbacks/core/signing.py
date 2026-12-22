"""Callback signatures, as defined by the Standard Webhooks specification.

The signature covers the message id, the timestamp, and the exact body bytes.
A receiver can then reject a forged body, a body replayed under another id,
and an old message replayed later.
"""

import base64
import hashlib
import hmac

WHSEC_PREFIX = "whsec_"
SIGNATURE_VERSION = "v1"


def decode_secret(secret: str) -> bytes:
    """Returns the key bytes of a webhook secret.

    Raises:
        ValueError: The part after ``whsec_`` is empty or isn't valid base64.
    """
    key = base64.b64decode(secret.removeprefix(WHSEC_PREFIX), validate=True)
    if not key:
        raise ValueError("The webhook secret holds no key.")
    return key


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    """Returns the ``webhook-signature`` header value for one attempt.

    Args:
        secret: The caller's webhook secret: ``whsec_`` followed by the
            base64-encoded key.
        message_id: The ``webhook-id`` header value.
        timestamp: The ``webhook-timestamp`` header value, in Unix seconds.
        body: The exact bytes that are sent.
    """
    key = decode_secret(secret)
    signed = f"{message_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return f"{SIGNATURE_VERSION},{base64.b64encode(digest).decode()}"


def sign_with_each(secrets: list[str], message_id: str, timestamp: int, body: bytes) -> str:
    """Returns one header value that holds a signature for each secret, in order.

    While a caller rotates its secret, a callback carries a signature for the
    new secret and one for the old. A receiver that knows either one accepts it.
    """
    return " ".join(sign(secret, message_id, timestamp, body) for secret in secrets)


def verify(secret: str, message_id: str, timestamp: int, body: bytes, signature: str) -> bool:
    """Returns whether a ``webhook-signature`` header value matches the message.

    The header can hold several space-separated signatures, which is how a
    sender rotates secrets. One match is enough. The comparison takes the same
    time whether or not the signatures match.
    """
    expected = sign(secret, message_id, timestamp, body)
    return any(hmac.compare_digest(expected, candidate) for candidate in signature.split())
