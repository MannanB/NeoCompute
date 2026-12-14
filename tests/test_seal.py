"""The encryption that carries your bucket's key through a Kaggle kernel's source."""

import pytest

from neocompute.runtime import seal


@pytest.mark.parametrize("data", [b"", b"x", b"secret" * 10_000])
def test_round_trip(data):
    key = seal.new_key()
    sealed = seal.seal(key, data)
    assert seal.unseal(key, sealed) == data
    assert b"secret" not in sealed
    assert seal.seal(key, data) != sealed  # a fresh nonce every time


def test_a_wrong_key_or_a_changed_byte_is_refused():
    key = seal.new_key()
    sealed = bytearray(seal.seal(key, b"secret"))
    with pytest.raises(ValueError):
        seal.unseal(seal.new_key(), bytes(sealed))
    for i in range(len(sealed)):
        changed = bytearray(sealed)
        changed[i] ^= 1
        with pytest.raises(ValueError):
            seal.unseal(key, bytes(changed))
    with pytest.raises(ValueError):
        seal.unseal(key, b"")
