"""Named persistent volumes.

For now volumes exist on the local provider only, as a directory shared by
all local jobs. Syncing volumes across providers (download before a run,
upload on commit) comes later.
"""

from __future__ import annotations

import re

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class Volume:
    def __init__(self, name: str) -> None:
        if not _NAME.match(name):
            raise ValueError(f"Invalid volume name {name!r}: use letters, digits, '.', '_' or '-'")
        self.name = name

    def __repr__(self) -> str:
        return f"Volume({self.name!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Volume) and other.name == self.name

    def __hash__(self) -> int:
        return hash(("Volume", self.name))
