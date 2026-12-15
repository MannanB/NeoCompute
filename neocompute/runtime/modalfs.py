"""``modal://<volume>/<path>``: a Modal Volume as an fsspec filesystem, through Modal's API.

Standard library, fsspec and the ``modal`` package only: jobs use it too. Inside
a Modal container it uses the container's own identity; anywhere else it needs a
Modal login (``MODAL_TOKEN_ID`` / ``MODAL_TOKEN_SECRET`` or ``~/.modal.toml``).

Every call goes to Modal's servers, so what one writer uploads is seen by the
next reader at once (a mounted volume would need ``commit``/``reload``).
Options: ``environment_name``.
"""

from __future__ import annotations

import io
from typing import Any

from fsspec.spec import AbstractFileSystem

PROTOCOL = "modal"


def _missing(exc: Exception) -> bool:
    name = type(exc).__name__
    return name == "NotFoundError" or "not found" in str(exc).lower() or "no such file" in str(exc).lower()


class ModalVolumeFileSystem(AbstractFileSystem):
    protocol = PROTOCOL
    root_marker = ""
    cachable = True

    def __init__(self, environment_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.environment_name = environment_name
        self._volumes: dict[str, Any] = {}

    @classmethod
    def _strip_protocol(cls, path: Any) -> str:
        path = str(path)
        if path.startswith(f"{PROTOCOL}://"):
            path = path[len(PROTOCOL) + 3 :]
        return path.strip("/")

    def _split(self, path: str) -> tuple[Any, str]:
        path = self._strip_protocol(path)
        name, _, inner = path.partition("/")
        if name not in self._volumes:
            import modal

            self._volumes[name] = modal.Volume.from_name(name, create_if_missing=True, environment_name=self.environment_name)
        return self._volumes[name], "/" + inner

    def _full(self, volume_path: str, entry_path: str) -> str:
        name = volume_path.split("/", 1)[0]
        return f"{name}/{entry_path.strip('/')}".rstrip("/")

    # Reading

    def ls(self, path: str, detail: bool = True, **kwargs: Any) -> list[Any]:
        volume, inner = self._split(path)
        try:
            entries = volume.listdir(inner)
        except Exception as exc:
            if _missing(exc):
                raise FileNotFoundError(path) from None
            raise
        name = self._strip_protocol(path).split("/", 1)[0]
        found = []
        for entry in entries:
            kind = "directory" if getattr(entry.type, "name", str(entry.type)).upper() == "DIRECTORY" else "file"
            full = self._full(name, entry.path)
            found.append({"name": full, "size": int(getattr(entry, "size", 0) or 0), "type": kind})
        if not found and not self._is_dir_marker(volume, inner):
            raise FileNotFoundError(path)
        return found if detail else [f["name"] for f in found]

    @staticmethod
    def _is_dir_marker(volume: Any, inner: str) -> bool:
        return inner in ("/", "")

    def info(self, path: str, **kwargs: Any) -> dict[str, Any]:
        stripped = self._strip_protocol(path)
        parent = stripped.rsplit("/", 1)[0] if "/" in stripped else stripped
        if parent == stripped:
            return {"name": stripped, "size": 0, "type": "directory"}
        for entry in self.ls(parent, detail=True):
            if entry["name"].rstrip("/") == stripped:
                return entry
        raise FileNotFoundError(path)

    def cat_file(self, path: str, start: int | None = None, end: int | None = None, **kwargs: Any) -> bytes:
        volume, inner = self._split(path)
        buffer = io.BytesIO()
        try:
            volume.read_file_into_fileobj(inner, buffer)
        except Exception as exc:
            if _missing(exc):
                raise FileNotFoundError(path) from None
            raise
        return buffer.getvalue()[start:end]

    def get_file(self, rpath: str, lpath: str, **kwargs: Any) -> None:
        volume, inner = self._split(rpath)
        try:
            with open(lpath, "wb") as f:
                volume.read_file_into_fileobj(inner, f)
        except Exception as exc:
            if _missing(exc):
                raise FileNotFoundError(rpath) from None
            raise

    def _open(self, path: str, mode: str = "rb", **kwargs: Any) -> Any:
        if "r" in mode:
            return io.BytesIO(self.cat_file(path))
        fs = self

        class _Writer(io.BytesIO):
            def close(self) -> None:
                if not self.closed:
                    fs.pipe_file(path, self.getvalue())
                super().close()

        return _Writer()

    # Writing

    def pipe_file(self, path: str, value: bytes, **kwargs: Any) -> None:
        volume, inner = self._split(path)
        with volume.batch_upload(force=True) as batch:
            batch.put_file(io.BytesIO(value), inner)

    def put_file(self, lpath: str, rpath: str, **kwargs: Any) -> None:
        volume, inner = self._split(rpath)
        with volume.batch_upload(force=True) as batch:
            batch.put_file(lpath, inner)

    def makedirs(self, path: str, exist_ok: bool = False) -> None:
        pass  # directories exist as soon as a file is in them

    def mkdir(self, path: str, create_parents: bool = True, **kwargs: Any) -> None:
        pass

    def rm_file(self, path: str) -> None:
        volume, inner = self._split(path)
        try:
            volume.remove_file(inner)
        except Exception as exc:
            if _missing(exc):
                raise FileNotFoundError(path) from None
            raise

    def rm(self, path: Any, recursive: bool = False, maxdepth: int | None = None) -> None:
        for one in path if isinstance(path, list) else [path]:
            volume, inner = self._split(one)
            try:
                volume.remove_file(inner, recursive=recursive)
            except Exception as exc:
                if _missing(exc):
                    raise FileNotFoundError(one) from None
                raise

    def mv(self, path1: str, path2: str, **kwargs: Any) -> None:
        data = self.cat_file(path1)
        self.pipe_file(path2, data)
        self.rm_file(path1)


def register() -> None:
    import fsspec

    fsspec.register_implementation(PROTOCOL, ModalVolumeFileSystem, clobber=True)
