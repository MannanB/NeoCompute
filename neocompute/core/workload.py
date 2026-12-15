"""Workloads: what is submitted to a provider.

The basic primitive is a command run in an environment. A Python function
call is a workload that runs the worker runtime on a serialized payload.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from neocompute.core.resources import ResourceSpec
from neocompute.runtime import serialization
from neocompute.runtime.worker import PAYLOAD_FILE, RESULT_FILE

DEFAULT_IGNORE: tuple[str, ...] = (".git", "__pycache__", "*.pyc", ".venv", "node_modules", ".DS_Store")


def host_python_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def _absolute_posix(value: str) -> str:
    path = PurePosixPath(value)
    if not path.is_absolute():
        raise ValueError(f"Remote path must be absolute: {value!r}")
    return str(path)


class Mount(BaseModel):
    """A snapshot of a local file or directory, copied when the job is submitted."""

    model_config = ConfigDict(frozen=True)

    source: str
    target: str
    is_dir: bool
    ignore: tuple[str, ...] = DEFAULT_IGNORE
    python_path: bool = False
    """Put the directory holding ``target`` on ``sys.path`` (``Image.add_local_python_source``)."""

    @field_validator("target")
    @classmethod
    def _check_target(cls, value: str) -> str:
        return _absolute_posix(value)


class VolumeMount(BaseModel):
    """A volume mounted at ``target``: built from ``source`` (read-only), or writable if it has none."""

    model_config = ConfigDict(frozen=True)

    name: str
    target: str
    source: dict[str, Any] | None = None
    """How to build it (see ``neocompute.core.volumes``); ``None`` for a writable volume."""
    key: str | None = None
    """Identity of the build: a hash of the pinned source."""
    payload: bytes | None = Field(default=None, repr=False)
    """The pickled function, for a function source."""
    on: str | None = None
    """Where a writable volume lives: a provider name or a storage URL; ``None`` for the home."""

    @property
    def writable(self) -> bool:
        return self.source is None

    @field_validator("target")
    @classmethod
    def _check_target(cls, value: str) -> str:
        return _absolute_posix(value)


class ImageSpec(BaseModel):
    """The environment a workload runs in."""

    model_config = ConfigDict(frozen=True)

    python_version: str = Field(default_factory=host_python_version)
    pip_packages: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    mounts: tuple[Mount, ...] = ()
    base_image: str | None = None
    """A container image to start from (``Image.from_registry``); it must have Python. Only providers
    that run containers you choose can use it (``Capabilities.registry_images``)."""
    apt_packages: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    """Shell commands run as root (or with sudo) before pip installs, once per machine."""
    use_uv: bool = False
    """Install pip packages with uv where it is available."""
    workdir: str | None = None
    """The directory calls start in."""

    @property
    def system_setup(self) -> bool:
        """Needs root on the machine: apt packages or shell commands."""
        return bool(self.apt_packages or self.commands)


class Workload(BaseModel):
    """A command plus everything needed to run it.

    ``inputs`` are small files placed in the job directory before the command
    starts; ``outputs`` are files the client reads back from it afterwards.
    The command runs with ``NEOCOMPUTE_JOB_DIR`` pointing at that directory.
    A leading ``"python"`` in ``command`` means the image's interpreter.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    kind: Literal["command", "python_function"] = "command"
    command: list[str]
    env: dict[str, str] = Field(default_factory=dict)
    secrets: dict[str, str] = Field(default_factory=dict, repr=False, exclude=True)
    resources: ResourceSpec = Field(default_factory=ResourceSpec)
    image: ImageSpec = Field(default_factory=ImageSpec)
    volumes: tuple[VolumeMount, ...] = ()
    inputs: dict[str, bytes] = Field(default_factory=dict, repr=False)
    outputs: tuple[str, ...] = ()


def python_function_workload(
    *,
    name: str,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
    resources: ResourceSpec,
    image: ImageSpec,
    volumes: tuple[VolumeMount, ...] = (),
    env: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
) -> Workload:
    return Workload(
        name=name,
        kind="python_function",
        command=["python", "-m", "neocompute.runtime.worker"],
        env={**image.env, **(env or {})},
        secrets=dict(secrets or {}),
        resources=resources,
        image=image,
        volumes=volumes,
        inputs={PAYLOAD_FILE: serialization.dumps_call(fn, args, dict(kwargs))},
        outputs=(RESULT_FILE,),
    )
