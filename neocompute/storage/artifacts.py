"""Content-addressed artifacts: large files referenced by URL and hash."""

from __future__ import annotations

import hashlib

from pydantic import BaseModel, ConfigDict

from neocompute.storage.base import Storage


class ArtifactRef(BaseModel):
    """A serializable reference to bytes stored in an artifact store."""

    model_config = ConfigDict(frozen=True)

    key: str
    url: str
    sha256: str
    size: int


class ArtifactStore:
    def __init__(self, storage: Storage, prefix: str = "blobs") -> None:
        self.storage = storage
        self.prefix = prefix.strip("/")

    async def put(self, data: bytes, *, suffix: str = "") -> ArtifactRef:
        """Store ``data`` once; later puts of the same bytes are free."""
        digest = hashlib.sha256(data).hexdigest()
        key = f"{self.prefix}/{digest}{suffix}"
        if not await self.storage.exists(key):
            await self.storage.put(key, data)
        return ArtifactRef(key=key, url=self.storage.url_for(key), sha256=digest, size=len(data))

    async def get(self, ref: ArtifactRef) -> bytes:
        data = await self.storage.get(ref.key)
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise ValueError(f"Artifact {ref.key} is corrupt: hash mismatch")
        return data
