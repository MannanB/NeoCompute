import asyncio

import pytest

from neocompute.errors import ConfigError
from neocompute.storage import Storage, open_storage
from neocompute.storage.huggingface import HuggingFaceStorage
from neocompute.storage.local import LocalStorage
from neocompute.storage.s3 import S3Storage


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(params=["local", "memory"])
def storage(request, tmp_path):
    if request.param == "local":
        return LocalStorage(tmp_path / "store")
    return Storage(f"memory://neocompute-test-{tmp_path.name}")


def test_put_get_list_delete(storage):
    async def scenario():
        await storage.put("jobs/a/payload.pkl", b"one")
        await storage.put("jobs/a/sub/x", b"two")
        await storage.put("jobs/b/payload.pkl", b"three")
        assert await storage.get("jobs/a/payload.pkl") == b"one"
        assert await storage.exists("jobs/a/sub/x")
        assert await storage.list("jobs/a") == ["jobs/a/payload.pkl", "jobs/a/sub/x"]
        await storage.delete_prefix("jobs/a")
        assert not await storage.exists("jobs/a/payload.pkl")
        assert await storage.get("jobs/b/payload.pkl") == b"three"
        await storage.delete_prefix("jobs/missing")  # no error
        with pytest.raises(FileNotFoundError):
            await storage.get("nope")

    run(scenario())


def test_open_storage_dispatch(tmp_path):
    assert isinstance(open_storage(str(tmp_path / "x")), LocalStorage)
    assert isinstance(open_storage((tmp_path / "y").as_uri()), LocalStorage)
    assert not open_storage(str(tmp_path)).remote_accessible
    s3 = open_storage("s3://bucket/prefix", endpoint_url="https://r2.example", key="AK", secret="SK")
    assert isinstance(s3, S3Storage)
    assert s3.remote_options() == {"client_kwargs": {"endpoint_url": "https://r2.example"}}
    assert s3.remote_secrets()["AWS_ACCESS_KEY_ID"] == "AK"
    assert "s3fs" in s3.remote_requirements()
    hf = open_storage("hf://buckets/me/stuff/jobs", token="hf_x")
    assert isinstance(hf, HuggingFaceStorage) and hf.bucket_id == "me/stuff"
    assert hf.remote_secrets() == {"HF_TOKEN": "hf_x"} and "token" not in hf.remote_options()
    with pytest.raises(ConfigError):
        HuggingFaceStorage("hf://datasets/me/x")
    assert type(open_storage("memory://x")) is Storage
