"""Mapping remote paths to their location in the current environment.

Container providers place mounts at their real target paths. The local
subprocess provider cannot write to paths like ``/data``, so it places them
inside the job directory and passes the mapping in ``NEOCOMPUTE_PATH_MAP``.
Code that should run everywhere opens files through ``resolve_path``::

    with open(neocompute.resolve_path("/data/config.json")) as f: ...
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath

ENV_PATH_MAP = "NEOCOMPUTE_PATH_MAP"


def resolve_path(path: str | os.PathLike[str]) -> Path:
    raw = os.environ.get(ENV_PATH_MAP)
    if not raw:
        return Path(path)
    mapping: dict[str, str] = json.loads(raw)
    target = PurePosixPath(os.fspath(path).replace("\\", "/"))  # Path("/data") is "\\data" on Windows
    best: tuple[PurePosixPath, str] | None = None
    for remote, local in mapping.items():
        remote_path = PurePosixPath(remote)
        if target == remote_path or remote_path in target.parents:
            if best is None or len(remote_path.parts) > len(best[0].parts):
                best = (remote_path, local)
    if best is None:
        return Path(path)
    return Path(best[1], *target.parts[len(best[0].parts) :])
