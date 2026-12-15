"""Google Cloud Storage (``gs://bucket/prefix``) through gcsfs.

Jobs on the ``gcp`` provider reach the bucket with their VM's service
account, so no credential leaves this machine. Other remote providers would
need a key file sent to them, which neocompute does not do: they are told
the storage is unreachable, and should use ``s3://`` or ``hf://buckets``.
Local jobs use your own credentials (``gcloud auth application-default login``).
"""

from __future__ import annotations

from typing import Any

from neocompute.storage.base import Storage

# Providers whose machines hold their own Google credentials.
AMBIENT_PROVIDERS = frozenset({"gcp"})


class GCSStorage(Storage):
    owner = "gcp"

    def __init__(self, url: str, **options: Any) -> None:
        super().__init__(url.replace("gcs://", "gs://", 1), **options)

    def remote_requirements(self) -> list[str]:
        return ["fsspec", "gcsfs"]

    def remote_options(self) -> dict[str, Any]:
        project = self.options.get("project")
        return {"project": project} if project else {}

    def reachable_from(self, provider: str) -> str | None:
        if provider in AMBIENT_PROVIDERS or provider.startswith("gcp"):
            return None
        return (
            f"storage {self.url} needs Google credentials, which neocompute only relies on for "
            f"GCP jobs; use s3:// or hf://buckets/... for {provider!r}"
        )
