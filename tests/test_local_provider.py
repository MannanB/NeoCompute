import asyncio
import os
import signal
import time

import pytest

import contract
import neocompute as nc
from neocompute.core.job import FailureKind, JobState
from neocompute.core.resources import ResourceSpec
from neocompute.core.workload import ImageSpec, Workload
from neocompute.errors import UnsupportedCapabilityError
from neocompute.providers.local import LocalProvider


def py(code, **kw):
    return Workload(name="t", command=["python", "-c", code], **kw)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def provider(tmp_path):
    return LocalProvider(tmp_path / "local")


async def submit_and_wait(provider, workload, job_id="job-1", timeout=30):
    handle = await provider.submit(workload, job_id)
    status = await provider.wait(handle, timeout=timeout, poll_interval=0.1)
    return handle, status


def test_success_logs_inputs_outputs(provider):
    code = (
        "import os, pathlib; d = pathlib.Path(os.environ['NEOCOMPUTE_JOB_DIR']);"
        "print('hello', os.environ['GREETING']);"
        "(d / 'out.txt').write_text((d / 'in.txt').read_text().upper())"
    )
    w = py(code, env={"GREETING": "hi"}, inputs={"in.txt": b"abc"}, outputs=("out.txt",))
    handle, status = run(submit_and_wait(provider, w))
    assert status.state is JobState.SUCCEEDED
    assert "hello hi" in run(provider.logs(handle))
    assert run(provider.fetch_outputs(handle, ["out.txt", "missing"])) == {"out.txt": b"ABC"}


def test_nonzero_exit_is_application_failure(provider):
    _, status = run(submit_and_wait(provider, py("raise SystemExit(3)")))
    assert (status.state, status.failure, status.exit_code) == (JobState.FAILED, FailureKind.APPLICATION, 3)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_signal_death_is_infrastructure_failure(provider):
    _, status = run(submit_and_wait(provider, py("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")))
    assert status.failure is FailureKind.INFRASTRUCTURE


def test_timeout(provider):
    w = py("import time; time.sleep(30)", resources=ResourceSpec(timeout=1))
    start = time.monotonic()
    handle, status = run(submit_and_wait(provider, w))
    assert status.failure is FailureKind.TIMEOUT
    assert time.monotonic() - start < 15
    assert "timeout" in run(provider.logs(handle))


def test_cancel(provider):
    async def scenario():
        handle = await provider.submit(py("import time; time.sleep(30)"), "job-c")
        assert (await provider.status(handle)).state is JobState.RUNNING
        await provider.cancel(handle)
        return await provider.status(handle)

    status = run(scenario())
    assert status.state is JobState.CANCELLED


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_lost_launcher_is_infrastructure_failure(provider):
    async def scenario():
        handle = await provider.submit(py("import time; time.sleep(30)"), "job-l")
        os.killpg(handle.data["pid"], signal.SIGKILL)
        return await provider.wait(handle, timeout=10, poll_interval=0.1)

    status = run(scenario())
    assert status.failure is FailureKind.INFRASTRUCTURE


def test_reattach_from_new_provider_instance(provider, tmp_path):
    async def scenario():
        handle = await provider.submit(py("import time; time.sleep(1)"), "job-r")
        fresh = LocalProvider(tmp_path / "local")
        assert (await fresh.status(handle)).state is JobState.RUNNING
        return await fresh.wait(handle, timeout=20, poll_interval=0.1)

    assert run(scenario()).state is JobState.SUCCEEDED


def test_resubmitting_same_job_id_does_not_rerun(provider):
    code = "import os, pathlib; p = pathlib.Path(os.environ['NEOCOMPUTE_JOB_DIR'], 'count'); p.write_text(str(int(p.read_text()) + 1) if p.exists() else '1')"

    async def scenario():
        h1, _ = await submit_and_wait(provider, py(code, outputs=("count",)), "job-d")
        h2 = await provider.submit(py(code), "job-d")
        assert h2.data["pid"] == h1.data["pid"]
        await provider.wait(h2, timeout=10)
        return await provider.fetch_outputs(h2, ["count"])

    assert run(scenario()) == {"count": b"1"}


def test_cleanup_removes_job_dir(provider):
    handle, _ = run(submit_and_wait(provider, py("pass")))
    run(provider.cleanup(handle))
    assert not os.path.exists(handle.data["job_dir"])


def test_offers_and_capabilities(provider, monkeypatch):
    monkeypatch.setattr(LocalProvider, "_gpus", lambda self: [("NVIDIA A10G", 22.5), ("NVIDIA A10G", 22.5)])
    (offer,) = run(provider.offers())
    assert offer.is_free and offer.cpu >= 1
    assert offer.gpu.count == 2 and offer.gpu.vram_gb == 22.5
    caps = provider.capabilities()
    assert caps.gpu and not caps.custom_images and caps.cancellation


def test_validate_checks_host_packages(provider):
    provider.validate(py("pass", image=ImageSpec(pip_packages=("pydantic>=2", "cloudpickle"))))
    with pytest.raises(UnsupportedCapabilityError, match="definitely-not-installed-pkg"):
        provider.validate(py("pass", image=ImageSpec(pip_packages=("definitely-not-installed-pkg",))))


def test_python_version_mismatch_warns(provider):
    with pytest.warns(UserWarning, match="Python 2.7"):
        provider.validate(py("pass", image=ImageSpec(python_version="2.7")))


def test_docker_command(provider, tmp_path):
    docker = LocalProvider(tmp_path / "d", mode="docker")
    w = Workload(
        name="t",
        command=["python", "-m", "neocompute.runtime.worker"],
        env={"A": "1"},
        secrets={"TOKEN": "s3cret"},
        image=ImageSpec(python_version="3.11", pip_packages=("numpy",)),
        resources=ResourceSpec(cpu=2, memory_gb=4),
    )
    cmd, env, on_timeout = docker._docker_command(w, tmp_path / "job", "job-x")
    assert cmd[:2] == ["docker", "run"]
    assert "python:3.11-slim" in cmd
    assert "s3cret" not in " ".join(cmd) and env["TOKEN"] == "s3cret"
    assert ["-e", "TOKEN"] == cmd[cmd.index("TOKEN") - 1 : cmd.index("TOKEN") + 1]
    assert "numpy" in cmd[-1] and cmd[-1].endswith("exec python -m neocompute.runtime.worker")
    assert ["--cpus", "2"] == cmd[cmd.index("--cpus") : cmd.index("--cpus") + 2]
    assert on_timeout == ["docker", "rm", "-f", "neocompute-job-x"]


def test_meets_the_contract():
    # No bucket needed locally: the home is a directory in the state dir.
    contract.check("local")
    assert nc.get_config().home is None


def test_meets_the_contract_with_a_home(remote_home):
    contract.check("local")
    assert (remote_home / "volumes" / contract.VOLUME).is_dir()
