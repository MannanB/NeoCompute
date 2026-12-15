"""``import neocompute.modal as modal``: Modal-style code runs unchanged."""

import asyncio
import os

import pytest

import neocompute.modal as modal
from neocompute.api.web import WebFunction

app = modal.App("compat", image=modal.Image.debian_slim().env({"FROM_IMAGE": "1"}), secrets=[modal.Secret.from_dict({"S": "x"})])


@app.function(memory=2048, cpu=(1, 2), retries=2, concurrency_limit=4)
def square(x: int) -> int:
    return x * x


@app.function(gpu="A100-80GB:2", container_idle_timeout=30, allow_concurrent_inputs=8)
def on_gpu():
    return 1


@app.function()
def env_and_ids():
    return os.environ.get("FROM_IMAGE"), os.environ.get("S"), modal.current_function_call_id() is not None, modal.is_local()


@app.function()
def gen(n):
    yield from range(n)


@app.cls(memory=1024)
class Model:
    name: str = modal.parameter(default="tiny")

    @modal.enter()
    def load(self):
        self.prefix = self.name.upper()

    @modal.method()
    def run(self, x):
        return f"{self.prefix}-{x}"


@app.function()
@modal.asgi_app()
def web():
    return None


@app.local_entrypoint()
def main():
    return square.remote(3)


def test_arguments_mean_what_they_mean_in_modal():
    res = square.resources
    assert res.memory_gb == 2.0 and (res.cpu, res.cpu_limit) == (1, 2)
    assert res.timeout == modal.MODAL_DEFAULT_TIMEOUT == 300
    assert square.retries.max_retries == 2 and square.max_containers == 4
    gpu = on_gpu.resources.gpu
    assert (gpu.type, gpu.count, gpu.min_vram) == ("A100", 2, 80)
    assert on_gpu.pool.scaledown_window == 30 and on_gpu.pool.max_inputs == 8
    assert Model._template.resources.memory_gb == 1.0
    assert isinstance(web, WebFunction) and web.web["kind"] == "asgi"


def test_calls_work_as_in_modal():
    with app.run():
        assert square.remote(4) == 16
        assert list(square.map([1, 2, 3])) == [1, 4, 9]
        assert square.local(5) == 25
        assert env_and_ids.remote() == ("1", "x", True, False)
        assert list(gen.remote_gen(3)) == [0, 1, 2]
        assert Model(name="m").run.remote(1) == "M-1"
        assert main() == 9
        assert modal.FunctionCall.gather(square.spawn(2), square.spawn(3)) == [4, 9]

    async def run_async():
        a = await square.remote.aio(6)
        b = [x async for x in square.map.aio([1, 2])]
        return a, b

    assert asyncio.run(run_async()) == (36, [1, 4])


def test_unsupported_things_say_so():
    with pytest.raises(modal.exception.InvalidError, match="network file systems"):
        app.function(network_file_systems={"/x": object()})(lambda: 1)
    with pytest.raises(modal.exception.InvalidError, match="blocking the network"):
        app.function(block_network=True)(lambda: 1)
    with pytest.warns(UserWarning, match="region"):
        app.function(region="us-east")(lambda: 1)
    with pytest.raises(NotImplementedError, match="fastapi_endpoint"):
        modal.fastapi_endpoint()
    with pytest.raises(NotImplementedError):
        modal.Image.debian_slim().run_function(print)
    with pytest.raises(AttributeError, match="not supported"):
        modal.NetworkFileSystem  # noqa: B018


def test_shared_objects_and_names():
    d = modal.Dict.from_name("compat-dict", create_if_missing=True)
    d["k"] = "v"
    assert modal.Dict.from_name("compat-dict")["k"] == "v"
    assert modal.Volume.from_name("compat-vol", create_if_missing=True).name == "compat-vol"
    assert modal.exception.NotFoundError is modal.exception.NotFoundError
    from neocompute.modal.exception import InvalidError, NotFoundError  # noqa: F401
