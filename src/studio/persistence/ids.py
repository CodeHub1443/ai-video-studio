"""ULID-style identifiers (design section 2.2): 26 Crockford base32 characters, a 48-bit millisecond time and 80
random bits. They match ``studio.domain.ids.ID_RE``. Id generation is deliberately outside the domain."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Protocol

from studio.domain.ids import ID_RE
from studio.persistence.clock import Clock, SystemClock

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ID_LENGTH = 26


class IdFactory(Protocol):
    def new_id(self) -> str: ...


def _encode(value: int, length: int) -> str:
    chars: list[str] = []
    for _ in range(length):
        chars.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(chars))


class UlidFactory:
    """Monotonic within one millisecond: a second id in the same millisecond increments the random part, so
    ids from one factory sort in creation order."""

    def __init__(
        self,
        clock: Clock | None = None,
        random_bytes: Callable[[int], bytes] = os.urandom,
    ) -> None:
        self._clock = clock or SystemClock()
        self._random = random_bytes
        self._last_ms = -1
        self._last_random = 0

    def new_id(self) -> str:
        millis = int(self._clock.now().timestamp() * 1000)
        if millis > self._last_ms:
            self._last_ms = millis
            self._last_random = int.from_bytes(self._random(10), "big")
        else:
            self._last_random = (self._last_random + 1) % (1 << 80)
        text = _encode(self._last_ms & ((1 << 48) - 1), 10) + _encode(self._last_random, 16)
        assert len(text) == ID_LENGTH and ID_RE.fullmatch(text)
        return text
