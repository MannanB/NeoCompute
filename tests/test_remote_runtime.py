"""The remote path end to end: bundle, bootstrap script, worker remote mode and storage."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import io

import pytest

from neocompute.core import bundle
from neocompute.core.resources import ResourceSpec
from neocompute.core.workload import ImageSpec, Mount, python_function_workload
from neocompute.runtime import bootstrap, serialization
from neocompute.runtime.modal_entry import run as modal_run
from neocompute.runtime.worker import MANIFEST_FILE, RESULT_FILE
from neocompute.storage import Storage


def where_am_i(path):
    import neocompute
    from neocompute import resolve_path

    return neocompute.__file__, (resolve_path(path) / "data.txt").read_text(), os.environ.get("FROM_MANIFEST")


def make_workload(tmp_path, target, fn=where_am_i, args=None):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "data.txt").write_text("mounted")
    (src / "junk.pyc").write_text("ignored")
    image = ImageSpec(mounts=(Mount(source=str(src), target=target, is_dir=True),), env={"FROM_MANIFEST": "yes"})
    return python_function_workload(
        name="t", fn=fn, args=args if args is not None else (target,), kwargs={}, resources=ResourceSpec(), image=image, env=image.env
    )


def run_script(script, cwd, timeout=120):
    # -I: ignore PYTHONPATH and the user site, like a fresh environment would.
    env = {k: v for k, v in os.environ.items() if not k.startswith("NEOCOMPUTE")}
    # A file, not -c: Linux caps one argument at 128 KB and inlined scripts are bigger.
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(script)
    try:
        return subprocess.run([sys.executable, "-I", f.name], cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    finally:
        os.unlink(f.name)


def test_mount_archives_are_deterministic(tmp_path):
    src = tmp_path / "d"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "a.py").write_text("x = 1")
    (src / ".git").mkdir()
    (src / ".git" / "HEAD").write_text("ref")
    mount = Mount(source=str(src), target="/app", is_dir=True)
    first = bundle.archive_mount(mount)
    os.utime(src / "pkg" / "a.py", (1, 1))
    assert bundle.archive_mount(mount) == first
    names = tarfile.open(fileobj=io.BytesIO(first)).getnames()
    assert names == ["pkg/a.py"]


def test_job_files_and_runtime_archive(tmp_path):
    files = bundle.job_files(make_workload(tmp_path, "/app/src"))
    manifest = json.loads(files[MANIFEST_FILE])
    assert manifest["inputs"] == ["payload.pkl"] and manifest["env"] == {"FROM_MANIFEST": "yes"}
    (mount,) = manifest["mounts"]
    assert mount["target"] == "/app/src" and mount["archive"] in files
    assert bundle.runtime_archive() == bundle.runtime_archive()
    reqs = bundle.requirements(make_workload(tmp_path, "/x"), ["fsspec", "fsspec"])
    assert reqs[0].startswith("cloudpickle==") and reqs.count("fsspec") == 1


@pytest.mark.skipif(os.name == "nt", reason="on Windows mounts always go in the job directory (tested below)")
def test_bootstrap_inline_runs_from_runtime_zip(tmp_path):
    target = str(tmp_path / "placed")  # writable: mount lands at its real path
    files = bundle.job_files(make_workload(tmp_path, target))
    script = bootstrap.render(
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}",
        requirements=bundle.requirements(make_workload(tmp_path, target)),
        runtime=bundle.runtime_archive(),
        runtime_sha256=bundle.runtime_digest(),
        files=files,
        work_dir=str(tmp_path / "work"),
        output_dir=str(tmp_path / "out"),
    )
    proc = run_script(script, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = serialization.loads((tmp_path / "out" / RESULT_FILE).read_bytes())
    assert result["ok"], result
    module_file, data, env = result["value"]
    assert ".zip" in module_file  # imported from the runtime zip, not the installed package
    assert data == "mounted" and env == "yes"
    assert (tmp_path / "placed" / "data.txt").exists() and not (tmp_path / "placed" / "junk.pyc").exists()


def test_bootstrap_via_storage_with_unwritable_mount(tmp_path):
    storage = Storage((tmp_path / "bucket").as_uri(), auto_mkdir=True)
    target = "/neocompute-test-unwritable/src"  # cannot be created: falls back to the job dir
    workload = make_workload(tmp_path, target)

    async def upload():
        for name, data in bundle.job_files(workload).items():
            await storage.put(f"jobs/j1/{name}", data)
        await storage.put("blobs/runtime.zip", bundle.runtime_archive())

    asyncio.run(upload())
    script = bootstrap.render(
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}",
        requirements=bundle.requirements(workload, storage.remote_requirements()),
        runtime_url=storage.url_for("blobs/runtime.zip"),
        runtime_sha256=hashlib.sha256(bundle.runtime_archive()).hexdigest(),
        job_url=storage.url_for("jobs/j1"),
    )
    proc = run_script(script, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = serialization.loads(asyncio.run(storage.get(f"jobs/j1/{RESULT_FILE}")))
    assert result["ok"], result
    assert result["value"][1] == "mounted"


def test_bootstrap_rejects_python_mismatch(tmp_path):
    script = bootstrap.render(
        python_version="2.7", requirements=[], runtime=b"", runtime_sha256="x", files={}, output_dir=str(tmp_path)
    )
    proc = run_script(script, tmp_path)
    assert proc.returncode == 3 and "Python" in proc.stderr


def test_bootstrap_requires_one_runtime_source():
    with pytest.raises(ValueError):
        bootstrap.render(python_version="3.12", requirements=[], runtime_sha256="x")


def test_prepare_failure_is_reported(tmp_path):
    files = bundle.job_files(make_workload(tmp_path, "/x"))
    manifest = json.loads(files[MANIFEST_FILE])
    manifest["mounts"][0]["archive"] = "mounts/missing"
    files[MANIFEST_FILE] = json.dumps(manifest).encode()
    out = modal_run(files, [RESULT_FILE])
    result = serialization.loads(out["outputs"][RESULT_FILE])
    assert out["exit_code"] == 1 and result["stage"] == "prepare"


def test_modal_entry_runs_worker(tmp_path):
    def shout(word):
        print("working on", word)
        return word.upper()

    workload = python_function_workload(
        name="t", fn=shout, args=("hi",), kwargs={}, resources=ResourceSpec(), image=ImageSpec()
    )
    out = modal_run(bundle.job_files(workload), [RESULT_FILE, "missing"])
    assert out["exit_code"] == 0 and "working on hi" in out["logs"]
    assert serialization.loads(out["outputs"][RESULT_FILE]) ["value"] == "HI"
