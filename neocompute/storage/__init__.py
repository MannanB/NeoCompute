"""Pluggable storage backends."""

from __future__ import annotations

from typing import Any

from neocompute.storage.base import Storage

__all__ = ["Storage", "open_storage"]


def local_path(url: str) -> str:
    """The filesystem path of a plain path or ``file://`` URL (``file:///C:/x`` is ``C:\\x`` on Windows)."""
    if not url.startswith("file://"):
        return url
    from urllib.parse import unquote, urlparse
    from urllib.request import url2pathname

    parsed = urlparse(url)
    path = url2pathname(unquote(parsed.path))
    return f"//{parsed.netloc}{path}" if parsed.netloc not in ("", "localhost") else path


def open_storage(url: str, **options: Any) -> Storage:
    """Pick a backend from the URL scheme: a plain path, ``file://``, ``s3://``, ``gs://``, ``hf://buckets/...``,
    ``modal://<volume>`` or any fsspec URL."""
    if "://" not in url or url.startswith("file://"):
        from neocompute.storage.local import LocalStorage

        return LocalStorage(local_path(url))
    if url.startswith(("s3://", "s3a://")):
        from neocompute.storage.s3 import S3Storage

        return S3Storage(url, **options)
    if url.startswith(("gs://", "gcs://")):
        from neocompute.storage.gcs import GCSStorage

        return GCSStorage(url, **options)
    if url.startswith("modal://"):
        from neocompute.storage.modal import ModalStorage

        return ModalStorage(url, **options)
    if url.startswith("hf://"):
        from neocompute.storage.huggingface import HuggingFaceStorage

        return HuggingFaceStorage(url, **options)
    return Storage(url, **options)
