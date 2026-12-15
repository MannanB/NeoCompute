"""Modal Volume storage: ``modal://<volume>/<prefix>``.

Files go through Modal's API (see ``neocompute.runtime.modalfs``). The volume
is created on first use. Jobs on Modal use their own container identity; jobs
anywhere else get your Modal login as secrets.
"""

from __future__ import annotations

from typing import Any

from neocompute.errors import ConfigError
from neocompute.storage.base import Storage


class ModalStorage(Storage):
    owner = "modal"

    def __init__(self, url: str, **options: Any) -> None:
        if not url.startswith("modal://") or not url[len("modal://") :].strip("/"):
            raise ConfigError(f"Modal storage URL must look like modal://<volume>[/prefix], got {url!r}")
        import neocompute.runtime  # noqa: F401 - registers the modal:// protocol

        super().__init__(url, **options)

    def remote_requirements(self) -> list[str]:
        return ["fsspec", "modal"]

    def remote_options(self) -> dict[str, Any]:
        return dict(self.options)

    def remote_secrets(self) -> dict[str, str]:
        from neocompute import credentials

        found = credentials.portable("modal")
        return dict(found.env) if isinstance(found, credentials.Portable) else {}

    def remote_secrets_for(self, provider: str) -> dict[str, str]:
        return {} if provider == "modal" else self.remote_secrets()

    def reachable_from(self, provider: str) -> str | None:
        if provider == "modal" or self.remote_secrets():
            return None
        return "needs your Modal login to reach a Modal Volume (run `modal token new`)"
