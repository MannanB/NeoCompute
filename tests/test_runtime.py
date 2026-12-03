import os
import subprocess
import sys
from pathlib import Path

import cloudpickle

from neocompute.runtime import serialization
from neocompute.runtime.paths import ENV_PATH_MAP, resolve_path
from neocompute.runtime.worker import PAYLOAD_FILE, RESULT_FILE, run


class Point:
    def __init__(self, x, y):
        self.x, self.y = x, y


class NeedsTwoArgs(Exception):
    def __init__(self, a, b):
        super().__init__(f"{a}/{b}")


def add(a, b=0):
    return a + b


def norm(p):
    return (p.x**2 + p.y**2) ** 0.5


def raise_bad():
    raise NeedsTwoArgs(1, 2)


def test_user_module_detection():
    assert serialization.is_user_module(sys.modules[__name__])
    assert not serialization.is_user_module(os)
    assert not serialization.is_user_module(cloudpickle)
    assert not serialization.is_user_module(serialization)


def test_user_functions_and_classes_pickled_by_value(tmp_path):
    data = serialization.dumps_call(norm, (Point(3, 4),), {})
    # Unpickle in a fresh interpreter that cannot import this test module.
    (tmp_path / PAYLOAD_FILE).write_bytes(data)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, "-m", "neocompute.runtime.worker", "--job-dir", str(tmp_path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert serialization.loads((tmp_path / RESULT_FILE).read_bytes()) ["value"] == 5.0
    assert __name__ not in cloudpickle.list_registry_pickle_by_value()


def test_worker_success_and_kwargs(tmp_path):
    (tmp_path / PAYLOAD_FILE).write_bytes(serialization.dumps_call(add, (1,), {"b": 2}))
    assert run(tmp_path) == 0
    assert serialization.loads((tmp_path / RESULT_FILE).read_bytes()) ["value"] == 3


def test_worker_application_error(tmp_path):
    def boom():
        raise KeyError("missing")

    (tmp_path / PAYLOAD_FILE).write_bytes(serialization.dumps_call(boom, (), {}))
    assert run(tmp_path) == 1
    result = serialization.loads((tmp_path / RESULT_FILE).read_bytes())
    assert result["ok"] is False and result["stage"] == "execute"
    assert result["exc_type"] == "builtins.KeyError"
    assert "boom" in result["traceback"]
    assert isinstance(serialization.loads(result["exception"]), KeyError)


def test_worker_unpicklable_exception_and_result(tmp_path):
    (tmp_path / PAYLOAD_FILE).write_bytes(serialization.dumps_call(raise_bad, (), {}))
    assert run(tmp_path) == 1
    result = serialization.loads((tmp_path / RESULT_FILE).read_bytes())
    assert result["exception"] is None and result["message"] == "1/2"

    import threading

    (tmp_path / PAYLOAD_FILE).write_bytes(serialization.dumps_call(threading.Lock, (), {}))
    assert run(tmp_path) == 1
    assert serialization.loads((tmp_path / RESULT_FILE).read_bytes())["stage"] == "serialize"


def test_worker_bad_payload(tmp_path):
    (tmp_path / PAYLOAD_FILE).write_bytes(b"not a pickle")
    assert run(tmp_path) == 1
    assert serialization.loads((tmp_path / RESULT_FILE).read_bytes())["stage"] == "load"


def test_resolve_path(monkeypatch):
    monkeypatch.delenv(ENV_PATH_MAP, raising=False)
    assert resolve_path("/data/x") == Path("/data/x")
    monkeypatch.setenv(ENV_PATH_MAP, '{"/data": "/tmp/vol", "/data/sub": "/tmp/sub", "/app": "/tmp/app"}')
    assert resolve_path("/data/x/y.txt") == Path("/tmp/vol/x/y.txt")
    assert resolve_path(Path("/data/x/y.txt")) == Path("/tmp/vol/x/y.txt")
    assert resolve_path("/data/sub/z") == Path("/tmp/sub/z")
    assert resolve_path("/data") == Path("/tmp/vol")
    assert resolve_path("/database") == Path("/database")
    assert resolve_path("/other") == Path("/other")
