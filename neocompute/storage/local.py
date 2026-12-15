"""Local filesystem storage. Not reachable by remote workers."""

from __future__ import annotations

import os
from pathlib import Path

from neocompute.storage.base import Storage


class LocalStorage(Storage):
    remote_accessible = False
    owner = "local"

    def __init__(self, path: str | os.PathLike[str]) -> None:
        root = Path(path).expanduser().absolute()
        root.mkdir(parents=True, exist_ok=True)
        super().__init__(root.as_uri(), auto_mkdir=True)

    def remote_options(self) -> dict[str, object]:
        return {"auto_mkdir": True}
