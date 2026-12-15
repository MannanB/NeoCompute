"""Hugging Face Hub storage, backed by a private bucket.

URLs look like ``hf://buckets/<namespace>/<bucket>/<prefix>``. The bucket is
created on first write, explicitly private (Hub buckets default to public).
"""

from __future__ import annotations

import re
from typing import Any

from neocompute.errors import ConfigError
from neocompute.storage.base import Storage

_BUCKET_URL = re.compile(r"^hf://buckets/(?P<ns>[^/]+)/(?P<name>[^/]+)(?:/(?P<prefix>.*))?$")


class HuggingFaceStorage(Storage):
    owner = "huggingface"

    def __init__(self, url: str, *, token: str | None = None, **options: Any) -> None:
        match = _BUCKET_URL.match(url.rstrip("/"))
        if not match:
            raise ConfigError(f"Hugging Face storage URL must look like hf://buckets/<namespace>/<bucket>[/prefix], got {url!r}")
        self.bucket_id = f"{match['ns']}/{match['name']}"
        self._token = token
        self._bucket_ready = False
        if token:
            options["token"] = token
        super().__init__(url, **options)

    @classmethod
    def for_bucket(cls, bucket_id: str, prefix: str = "", **options: Any) -> HuggingFaceStorage:
        url = f"hf://buckets/{bucket_id}" + (f"/{prefix.strip('/')}" if prefix else "")
        return cls(url, **options)

    def _prepare(self) -> None:
        if self._bucket_ready:
            return
        from huggingface_hub import HfApi

        HfApi(token=self._token).create_bucket(self.bucket_id, private=True, exist_ok=True)
        self._bucket_ready = True

    def remote_requirements(self) -> list[str]:
        return ["fsspec", "huggingface_hub"]

    def remote_options(self) -> dict[str, Any]:
        return {k: v for k, v in self.options.items() if k != "token"}

    def remote_secrets(self) -> dict[str, str]:
        from huggingface_hub import get_token

        token = self._token or get_token()
        return {"HF_TOKEN": token} if token else {}
