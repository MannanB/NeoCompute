"""Image builder. Each method returns a new ``Image``, and the original is left unchanged."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path

from neocompute.core.workload import DEFAULT_IGNORE, ImageSpec, Mount, host_python_version


class Image:
    def __init__(self, spec: ImageSpec | None = None) -> None:
        self.spec = spec or ImageSpec()

    @classmethod
    def python(cls, version: str | None = None) -> Image:
        """A Python image. Defaults to the client's version, which by-value pickling needs."""
        return cls(ImageSpec(python_version=version or host_python_version()))

    def _with(self, **changes: object) -> Image:
        return Image(self.spec.model_copy(update=changes))

    def pip_install(self, *packages: str | Iterable[str]) -> Image:
        flat: list[str] = []
        for item in packages:
            flat.extend([item] if isinstance(item, str) else item)
        return self._with(pip_packages=(*self.spec.pip_packages, *flat))

    def env(self, variables: Mapping[str, str]) -> Image:
        return self._with(env={**self.spec.env, **{k: str(v) for k, v in variables.items()}})

    def add_local_dir(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        ignore: Iterable[str] = DEFAULT_IGNORE,
    ) -> Image:
        """Snapshot a local directory into the image at ``remote_path`` when the job is submitted."""
        source = Path(local_path).expanduser().resolve()
        if not source.is_dir():
            raise NotADirectoryError(f"Not a directory: {local_path}")
        mount = Mount(source=str(source), target=remote_path, is_dir=True, ignore=tuple(ignore))
        return self._with(mounts=(*self.spec.mounts, mount))

    def add_local_file(self, local_path: str | os.PathLike[str], remote_path: str) -> Image:
        source = Path(local_path).expanduser().resolve()
        if not source.is_file():
            raise FileNotFoundError(f"Not a file: {local_path}")
        mount = Mount(source=str(source), target=remote_path, is_dir=False, ignore=())
        return self._with(mounts=(*self.spec.mounts, mount))

    def __repr__(self) -> str:
        return f"Image({self.spec!r})"
