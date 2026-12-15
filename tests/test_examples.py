"""The examples load, and what they ask for can be planned. Running them needs their packages and GPUs."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

import neocompute as nc
from neocompute.providers import register_provider
from neocompute.providers.local import LocalProvider

EXAMPLES = Path(__file__).parent.parent / "examples"


class GpuBox(LocalProvider):
    name = "gpu-box"

    def _gpus(self):
        return [("L4", 24.0)]


@pytest.fixture(autouse=True)
def gpu_box(monkeypatch):
    monkeypatch.setattr("neocompute.providers.local._total_memory_gb", lambda: 64.0)  # not the test machine's
    register_provider("gpu-box", GpuBox)
    nc.configure(provider="gpu-box")


@pytest.mark.parametrize("name", sorted(p.name for p in EXAMPLES.glob("*.py")))
def test_example_loads_and_every_function_can_be_placed(name):
    module = runpy.run_path(str(EXAMPLES / name), run_name="example")
    if name == "serve_llm.py":
        module["make_server"]("L4", 1.0, None)
    functions = [f for f in module.values() if isinstance(f, nc.Function)]
    assert functions or name == "serve_llm.py"
    for app in {f.app for f in functions} | ({module["app"]} if "app" in module else set()):
        for function in app.functions.values():
            spec = function.resources
            plan = nc.plan(gpu=spec.gpu, cpu=spec.cpu, memory=spec.memory_gb, timeout=spec.timeout)
            assert plan.candidates, f"{function.tag}: {plan.explain()}"


def test_examples_are_listed_in_their_readme():
    readme = (EXAMPLES / "README.md").read_text()
    for path in EXAMPLES.glob("*.py"):
        assert f"]({path.name})" in readme
