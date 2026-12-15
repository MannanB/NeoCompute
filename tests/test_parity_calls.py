"""Secrets, retries, the many-call forms, GPU fallbacks, classes, generators and nested calls."""

import asyncio
import os
from pathlib import Path

import pytest

import neocompute as nc
from neocompute.core.resources import GPU, ComputeOffer, GPUOffer, ResourceSpec
from neocompute.errors import ConfigError, RemoteError

app = nc.App("parity")


@app.function(secrets=[nc.Secret.from_dict(TOKEN="abc", NONE=None)])
def read_token():
    return os.environ.get("TOKEN"), "NONE" in os.environ


@app.function()
def add(a, b=0):
    return a + b


@app.function()
def fail_if(x):
    if x == 3:
        raise ValueError("three")
    return x


@app.function(retries=nc.Retries(3, initial_delay=0.05, backoff_coefficient=1.0))
def flaky(path, succeed_on):
    p = Path(path)
    n = int(p.read_text()) if p.exists() else 0
    p.write_text(str(n + 1))
    if n + 1 < succeed_on:
        raise ConnectionError(f"attempt {n + 1}")
    return n + 1


@app.function(retries=nc.Retries(3, initial_delay=0.05, retry_on=(ConnectionError,)))
def wrong_kind(path):
    p = Path(path)
    p.write_text(str(int(p.read_text()) + 1 if p.exists() else 1))
    raise KeyError("not retried")


@app.function()
def squares(n):
    for i in range(n):
        yield i * i


@app.function()
def broken_gen():
    yield 1
    raise RuntimeError("halfway")


@app.function()
async def async_double(x):
    await asyncio.sleep(0.01)
    return 2 * x


@app.function()
def calls_another(x):
    return add.remote(x, 100) + 1


@app.function()
def noisy():
    print("line one", flush=True)
    return "ok"


@app.cls()
class Counter:
    start: int = nc.parameter(default=10)
    label: str = nc.parameter(default="c")

    @nc.enter()
    def setup(self):
        self.base = self.start * 2

    @nc.method()
    def value(self, x):
        return f"{self.label}:{self.base + x}"

    @nc.method()
    def count_up(self, n):
        for i in range(n):
            yield self.base + i

    @nc.exit()
    def teardown(self):
        path = os.environ.get("COUNTER_EXIT_FILE")
        if path:
            Path(path).write_text("closed")

    def not_remote(self):
        return 1


@app.cls()
class Needs:
    size: int = nc.parameter()

    @nc.method()
    def get(self):
        return self.size


# Secrets


def test_secret_from_dict_reaches_the_job():
    assert read_token.remote() == ("abc", False)


def test_named_secrets_are_stored_privately_and_looked_up_per_call(tmp_path):
    nc.Secret.create("db", {"PASSWORD": "pw1"})
    path = nc.get_config().state_dir / "secrets.json"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert nc.Secret.list() == {"db": ["PASSWORD"]}
    with pytest.raises(ConfigError):
        nc.Secret.create("db", {"PASSWORD": "x"})

    f = app.function(secrets=[nc.Secret.from_name("db")])(lambda: os.environ["PASSWORD"])
    assert f.remote() == "pw1"
    nc.Secret.create("db", {"PASSWORD": "pw2"}, overwrite=True)
    assert f.remote() == "pw2"
    assert nc.Secret.delete("db")
    with pytest.raises(ConfigError, match="ncpt secret create db"):
        f.remote()


def test_secret_constructors(tmp_path, monkeypatch):
    monkeypatch.setenv("A_KEY", "1")
    assert nc.Secret.from_env("A_KEY").resolve() == {"A_KEY": "1"}
    with pytest.raises(ConfigError):
        nc.Secret.from_env("NOT_SET_ANYWHERE")
    assert nc.Secret.from_env("NOT_SET_ANYWHERE", required=False).resolve() == {}
    (tmp_path / ".env").write_text('# c\nexport X=1\nY="two words"\nZ=3 # note\n')
    assert nc.Secret.from_dotenv(tmp_path).resolve() == {"X": "1", "Y": "two words", "Z": "3"}
    with pytest.raises(ValueError):
        nc.Secret.from_dict({"bad key": "x"})
    with pytest.raises(ConfigError, match="lacks"):
        nc.Secret.create("s", {"A": "1"})
        nc.Secret.from_name("s", required_keys=["B"]).resolve()


def test_secret_values_are_not_written_with_the_call():
    nc.Secret.create("tok", {"TOKEN": "hush"})
    f = app.function(secrets=[nc.Secret.from_name("tok")], spot=True)(lambda: os.environ["TOKEN"])
    call = f.spawn()
    from neocompute.engine.call import call_file, load_call

    saved = call_file(call.call_id).read_bytes()
    assert b"hush" not in saved
    assert load_call(call.call_id)["workload"].secrets == {"TOKEN": "hush"}  # looked up again
    assert call.get() == "hush"


# Retries


def test_retries_run_the_call_again_until_it_succeeds(tmp_path):
    counter = tmp_path / "n"
    call = flaky.spawn(str(counter), 3)
    assert call.get() == 3
    assert call.attempt == 3


def test_retries_give_up(tmp_path):
    counter = tmp_path / "n"
    with pytest.raises(ConnectionError) as info:
        flaky.remote(str(counter), 10)
    assert counter.read_text() == "4"  # first try and 3 retries
    assert any("Gave up after 3 retries" in n for n in getattr(info.value, "__notes__", []))


def test_retry_on_limits_what_is_retried(tmp_path):
    counter = tmp_path / "n"
    with pytest.raises(KeyError):
        wrong_kind.remote(str(counter))
    assert counter.read_text() == "1"


def test_retries_policy():
    r = nc.Retries(5, initial_delay=1, backoff_coefficient=3, max_delay=10)
    assert [r.delay(i) for i in (1, 2, 3)] == [1, 3, 9]
    assert r.delay(4) == 10
    assert nc.Retries.coerce(2).max_retries == 2
    assert nc.Retries.coerce(0) is None
    only = nc.Retries(1, retry_on=KeyError)
    assert only.should_retry(KeyError()) and not only.should_retry(ValueError())
    assert only.should_retry(RemoteError("x", exc_type="mod.KeyError", remote_traceback="", job_id="j"))
    assert not nc.Retries(1).should_retry(nc.JobCancelledError("c"))


# Many calls


def test_starmap_for_each_spawn_map_and_gather(tmp_path):
    assert add.starmap([(1, 2), (3, 4)]) == [3, 7]
    assert add.map([1, 2], kwargs={"b": 5}) == [6, 7]
    assert sorted(add.map([3, 1, 2], order_outputs=False)) == [1, 2, 3]
    calls = add.spawn_map([1, 2], [10, 20])
    assert nc.FunctionCall.gather(*calls) == [11, 22]
    assert add.for_each([1, 2]) is None
    results = fail_if.map([1, 3], return_exceptions=True)
    assert results[0] == 1 and isinstance(results[1], ValueError)
    fail_if.for_each([3], ignore_exceptions=True)
    with pytest.raises(ValueError):
        fail_if.for_each([3])


def test_aio_forms():
    async def main():
        a = await add.remote.aio(1, 2)
        b = await add.map.aio([1, 2], [1, 1])
        c = [x async for x in add.starmap.aio([(5, 5)])]
        call = await add.spawn.aio(2, 2)
        d = await call.get.aio()
        e = await nc.FunctionCall.gather.aio(add.spawn(1, 1))
        return a, b, c, d, e

    assert asyncio.run(main()) == (3, [2, 3], [10], 4, [2])


def test_max_containers_caps_concurrent_jobs(tmp_path):
    marks = tmp_path / "marks"
    marks.mkdir()

    def busy(i):
        import time

        here = Path(str(marks))
        (here / f"{i}.start").write_text(str(time.time()))
        time.sleep(0.6)
        (here / f"{i}.end").write_text(str(time.time()))
        return i

    f = app.function(max_containers=1)(busy)
    calls = [f.spawn(i) for i in range(2)]
    assert nc.FunctionCall.gather(*calls) == [0, 1]
    first_end = float((marks / "0.end").read_text())
    second_start = float((marks / "1.start").read_text())
    assert second_start >= first_end - 0.05


# Resources


def test_gpu_fallbacks_rank_by_preference():
    spec = ResourceSpec(gpu=GPU(type="H100"), gpu_fallbacks=(GPU(type="A100"), GPU(type="L4")))
    h100 = ComputeOffer(provider="x", name="h", gpu=GPUOffer(type="H100", count=1, vram_gb=80), price_per_hour=0)
    a100 = ComputeOffer(provider="x", name="a", gpu=GPUOffer(type="A100", count=1, vram_gb=80), price_per_hour=0)
    t4 = ComputeOffer(provider="x", name="t", gpu=GPUOffer(type="T4", count=1, vram_gb=16), price_per_hour=0)
    assert h100.fit(spec) == (0, [])
    assert a100.fit(spec) == (1, [])
    index, reasons = t4.fit(spec)
    assert index == -1 and reasons


def test_resource_arguments():
    f = app.function(gpu=["H100", "A100:2"], cpu=(2, 4), memory=(8, 16), nonpreemptible=True)(lambda: 1)
    res = f.resources
    assert res.gpu.type == "H100" and res.gpu_fallbacks[0].count == 2
    assert (res.cpu, res.cpu_limit, res.memory_gb, res.memory_limit_gb, res.spot) == (2, 4, 8, 16, False)
    with pytest.raises(ValueError):
        app.function(memory=(8, 4))(lambda: 1)
    g = f.with_options(gpu="T4", timeout=60)
    assert g.resources.gpu.type == "T4" and g.resources.timeout == 60 and g.resources.cpu == 2
    assert f.resources.gpu.type == "H100"


# Generators, async, nested calls, output


def test_remote_gen_streams_items():
    assert list(squares.remote_gen(4)) == [0, 1, 4, 9]

    async def main():
        return [x async for x in squares.remote_gen.aio(3)]

    assert asyncio.run(main()) == [0, 1, 4]
    with pytest.raises(TypeError, match="remote_gen"):
        squares.remote(2)
    with pytest.raises(TypeError, match="remote"):
        list(add.remote_gen(1))


def test_remote_gen_raises_the_generators_error():
    got = []
    with pytest.raises(RuntimeError, match="halfway"):
        for item in broken_gen.remote_gen():
            got.append(item)
    assert got == [1]


def test_async_functions_are_awaited():
    assert async_double.remote(21) == 42


def test_functions_can_call_other_functions():
    assert calls_another.remote(1) == 102


def test_enable_output_shows_remote_prints(capfd):
    with nc.enable_output():
        assert noisy.remote() == "ok"
    assert "line one" in capfd.readouterr().out


# Classes


def test_cls_methods_run_remotely_with_parameters_and_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("COUNTER_EXIT_FILE", str(tmp_path / "exit"))
    assert Counter(start=1, label="a").value.remote(5) == "a:7"
    assert (tmp_path / "exit").read_text() == "closed"
    assert Counter().value.remote(0) == "c:20"
    assert Counter.value.remote(1) == "c:21"  # no required parameters: the class itself works
    assert Counter().value.map([1, 2]) == ["c:21", "c:22"]
    assert list(Counter(start=0).count_up.remote_gen(3)) == [0, 1, 2]
    assert Counter(start=2).value.local(1) == "c:5"


def test_cls_checks_parameters_and_methods():
    with pytest.raises(TypeError, match="needs parameter"):
        Needs()
    with pytest.raises(TypeError, match="no parameter"):
        Counter(nope=1)
    with pytest.raises(AttributeError, match="not a @nc.method"):
        Counter().not_remote  # noqa: B018
    assert Needs(size=3).get.remote() == 3
    assert Counter.with_options(timeout=30)().value.resources.timeout == 30
