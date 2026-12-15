"""Image extras, nc.Dict / nc.Queue, tunnels and web endpoints."""

import json
import os
import socket
import sys
import urllib.request
from pathlib import Path

import pytest

import neocompute as nc
from neocompute.api.image import read_pyproject, read_requirements
from neocompute.core.workload import python_function_workload
from neocompute.errors import NoEligibleOfferError, UnsupportedCapabilityError
from neocompute.providers.local import LocalProvider
from neocompute.runtime import bootstrap

app = nc.App("images")


# Images


def test_requirements_and_pyproject(tmp_path):
    (tmp_path / "base.txt").write_text("numpy==2.0\n")
    (tmp_path / "req.txt").write_text("# c\n-r base.txt\n--index-url https://x\nrequests>=2 # why\n\n")
    assert read_requirements(tmp_path / "req.txt") == ["numpy==2.0", "requests>=2"]
    (tmp_path / "pyproject.toml").write_text('[project]\nname="x"\ndependencies=["a"]\n[project.optional-dependencies]\ngpu=["b"]\n')
    assert read_pyproject(tmp_path / "pyproject.toml", ["gpu"]) == ["a", "b"]
    image = nc.Image.debian_slim().pip_install_from_requirements(tmp_path / "req.txt").uv_pip_install("c")
    assert image.spec.pip_packages == ("numpy==2.0", "requests>=2", "c") and image.spec.use_uv


def test_system_setup_and_registry_images_go_only_where_supported():
    image = nc.Image.debian_slim().apt_install("ffmpeg").run_commands("echo hi")
    assert image.spec.system_setup
    with pytest.raises(ValueError):
        nc.Image.debian_slim().apt_install("bad name;rm")
    f = app.function(image=image)(lambda: 1)
    with pytest.raises((UnsupportedCapabilityError, NoEligibleOfferError), match="apt_install"):
        f.remote()
    g = app.function(image=nc.Image.from_registry("nvidia/cuda:12.4.1-runtime-ubuntu22.04"))(lambda: 1)
    with pytest.raises((UnsupportedCapabilityError, NoEligibleOfferError), match="container images"):
        g.remote()
    docker = LocalProvider(root="/tmp/x", mode="docker")
    assert docker.capabilities().system_packages and docker.capabilities().registry_images


def test_bootstrap_carries_the_setup():
    workload = python_function_workload(
        name="w", fn=print, args=(), kwargs={}, resources=nc.ResourceSpec(),
        image=nc.Image.debian_slim().apt_install("git").run_commands("true").uv_pip_install("six").spec,
    )  # fmt: skip
    from neocompute.core import bundle

    script = bootstrap.render(python_version="3.12", requirements=[], runtime=b"x", runtime_sha256="0", setup=bundle.setup_spec(workload))
    import base64
    import re

    spec = json.loads(base64.b64decode(re.search(r'b64decode\("([^"]+)"\)', script).group(1)))
    assert spec["setup"] == {"apt": ["git"], "commands": ["true"], "uv": True}
    compile(script, "bootstrap", "exec")


def test_workdir_and_local_python_source(tmp_path, monkeypatch):
    pkg = tmp_path / "helperpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("VALUE = 41\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    image = nc.Image.debian_slim().add_local_python_source("helperpkg").workdir("/neocompute-test-workdir/inner")

    def where():
        import helperpkg

        return os.getcwd(), helperpkg.VALUE + 1

    cwd, value = app.function(image=image)(where).remote()
    assert value == 42
    assert cwd.replace("\\", "/").endswith("neocompute-test-workdir/inner")
    with pytest.raises(ModuleNotFoundError):
        nc.Image.debian_slim().add_local_python_source("no_such_module_here")


def test_imports_are_optional_only_here():
    image = nc.Image.debian_slim()
    with image.imports():
        import no_such_module_at_all  # noqa: F401
    assert nc.is_local()


# Dict and Queue


def test_dict_and_queue_from_here_and_from_jobs():
    d = nc.Dict.from_name("state")
    d["a"] = 1
    d.update({"b": 2}, c=3)
    q = nc.Queue.from_name("work")
    q.put_many([1, 2, 3])

    def job():
        d = nc.Dict.from_name("state", create_if_missing=False)
        q = nc.Queue.from_name("work")
        taken = q.get_many(2)
        d["from_job"] = sum(taken) + d["a"]
        q.put("back", partition="p")
        return taken

    assert app.function()(job).remote() == [1, 2]
    assert d["from_job"] == 4
    assert sorted(map(str, d.keys())) == ["a", "b", "c", "from_job"]
    assert d.pop("a") == 1 and "a" not in d and len(d) == 3
    assert q.get() == 3 and q.get(block=False) is None
    assert q.get(partition="p") == "back"
    assert q.get(timeout=0.3) is None
    with pytest.raises(KeyError):
        nc.Dict.from_name("never", create_if_missing=False)
    with nc.Queue.ephemeral() as eq:
        eq.put(1)
        assert eq.len() == 1
    assert eq.name not in nc.Queue.objects()


# Tunnels and web endpoints


@pytest.fixture
def stub_tunnel(tmp_path, monkeypatch):
    script = tmp_path / "tunnel.py"
    script.write_text("import sys, time\nprint('connecting', flush=True)\nprint('https://stub-tunnel.trycloudflare.com for', sys.argv[-1], flush=True)\ntime.sleep(600)\n")
    monkeypatch.setenv("NEOCOMPUTE_TUNNEL_COMMAND", f"{sys.executable} {script}")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_forward_publishes_the_address(stub_tunnel):
    port = _free_port()

    def serve_once():
        import http.server
        import threading

        server = http.server.HTTPServer(("127.0.0.1", port), http.server.SimpleHTTPRequestHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with nc.forward(port) as tunnel:
            import time

            time.sleep(3)
            return tunnel.url

    call = app.function()(serve_once).spawn()
    assert call.tunnels(timeout=30)[port].url == "https://stub-tunnel.trycloudflare.com"
    assert call.get() == "https://stub-tunnel.trycloudflare.com"


def test_web_server_runs_until_cancelled(stub_tunnel, tmp_path):
    port = _free_port()
    (tmp_path / "index.html").write_text("hello")

    @app.web_server(port, startup_timeout=30, timeout=120)
    def site():
        import subprocess

        subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", str(tmp_path)])

    call = site.spawn()
    try:
        assert call.get_web_url(timeout=60) == "https://stub-tunnel.trycloudflare.com"
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html").read() == b"hello"
        assert site.get_web_url() == "https://stub-tunnel.trycloudflare.com"
        assert not call.status().state.is_terminal
    finally:
        call.cancel()
    assert call.status().state.is_terminal
    with pytest.raises(TypeError):
        site.remote(1)


def test_asgi_app_adds_uvicorn():
    @app.asgi_app()
    def api():
        return None

    assert "uvicorn" in api.image.spec.pip_packages
    assert api.web == {"kind": "asgi", "port": 8000, "startup_timeout": 300.0}


def test_forward_outside_a_job_still_works(stub_tunnel):
    with nc.forward(_free_port()) as tunnel:
        assert tunnel.host == "stub-tunnel.trycloudflare.com"
        assert tunnel.tls_socket == ("stub-tunnel.trycloudflare.com", 443)
    assert Path(".").exists()


def test_modal_provider_builds_the_image_it_is_given():
    pytest.importorskip("modal")
    from neocompute.core.resources import GPUOffer, ResourceSpec
    from neocompute.providers.modal import ModalProvider

    spec = (
        nc.Image.from_registry("nvidia/cuda:12.4.1-runtime-ubuntu22.04")
        .apt_install("ffmpeg")
        .run_commands("echo hi")
        .uv_pip_install("six")
        .spec
    )
    workload = python_function_workload(
        name="w", fn=print, args=(), kwargs={}, image=spec,
        resources=ResourceSpec(cpu=1, cpu_limit=2, memory_gb=2, memory_limit_gb=4, timeout=60),
    )  # fmt: skip
    offer = nc.ComputeOffer(provider="modal", name="L4", gpu=GPUOffer(type="L4", count=1, vram_gb=24))
    options = ModalProvider(root="/tmp/x")._function_options(workload, offer)
    assert options["cpu"] == (1, 2) and options["memory"] == (2048, 4096) and options["gpu"] == "L4"
    assert type(options["image"]).__name__ == "Image"
    provider = ModalProvider(root="/tmp/x")
    plain = workload.model_copy(update={"image": nc.Image.debian_slim().spec})
    assert provider._app_name(workload, offer) != provider._app_name(plain, offer)  # a new image is a new app
