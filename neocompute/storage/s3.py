"""S3-compatible storage (AWS S3, R2, MinIO, B2...) through s3fs.

    open_storage("s3://bucket/prefix", endpoint_url="https://<account>.r2.cloudflarestorage.com")

Credentials come from the usual AWS environment variables or from
``key``/``secret`` options; they are sent to workers as secrets only.
"""

from __future__ import annotations

import os
from typing import Any

from neocompute.storage.base import Storage

_AWS_ENV = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_DEFAULT_REGION", "AWS_REGION")


class S3Storage(Storage):
    def __init__(self, url: str, *, endpoint_url: str | None = None, key: str | None = None, secret: str | None = None, **options: Any) -> None:
        if endpoint_url:
            options.setdefault("client_kwargs", {})["endpoint_url"] = endpoint_url
        if key:
            options["key"] = key
        if secret:
            options["secret"] = secret
        self._endpoint_url = endpoint_url
        super().__init__(url, **options)

    def remote_requirements(self) -> list[str]:
        return ["fsspec", "s3fs"]

    def remote_options(self) -> dict[str, Any]:
        return {k: v for k, v in self.options.items() if k not in ("key", "secret", "token")}

    def remote_secrets(self) -> dict[str, str]:
        secrets = {k: os.environ[k] for k in _AWS_ENV if os.environ.get(k)}
        if "key" in self.options:
            secrets["AWS_ACCESS_KEY_ID"] = self.options["key"]
        if "secret" in self.options:
            secrets["AWS_SECRET_ACCESS_KEY"] = self.options["secret"]
        return secrets
