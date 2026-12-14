"""Encrypting small blobs with a shared key, using only the standard library.

Used where something private has to pass through a place that is merely
unlisted: credentials in a Kaggle kernel's source, and a detached run's state
in the home. The keystream is SHAKE-256 over the key and a fresh random nonce,
and an HMAC-SHA256 tag over nonce and ciphertext is checked before decrypting.
"""

import hashlib
import hmac
import os

KEY_BYTES = 32


def new_key() -> bytes:
    return os.urandom(KEY_BYTES)


def _xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    stream = hashlib.shake_256(b"neocompute-stream" + key + nonce).digest(len(data))
    return (int.from_bytes(data, "big") ^ int.from_bytes(stream, "big")).to_bytes(len(data), "big")


def _tag(key: bytes, body: bytes) -> bytes:
    return hmac.new(hashlib.sha256(b"neocompute-tag" + key).digest(), body, hashlib.sha256).digest()


def seal(key: bytes, data: bytes) -> bytes:
    nonce = os.urandom(16)
    body = nonce + _xor(key, nonce, data)
    return _tag(key, body) + body


def unseal(key: bytes, sealed: bytes) -> bytes:
    """Raises ``ValueError`` if ``sealed`` was not made with ``key`` or was changed."""
    tag, body = sealed[:32], sealed[32:]
    if len(body) < 16 or not hmac.compare_digest(tag, _tag(key, body)):
        raise ValueError("wrong key, or the data was changed")
    return _xor(key, body[:16], body[16:])
