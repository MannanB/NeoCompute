"""Image builder. Each method returns a new ``Image``, and the original is left unchanged.

There is no image build step: a job's machine installs what the image lists
when it starts (pip packages each time on fresh machines; ``apt_install`` and
``run_commands`` once per machine), except on Modal, where neocompute builds
a real Modal image and caches it.

Where it can run:

* ``pip_install`` and friends: every provider except the local one in
  subprocess mode, which checks the packages are already installed here.
* ``apt_install`` / ``run_commands``: providers whose jobs have root (not the local
  subprocess mode or your SSH machine).
* ``from_registry``: providers that run a container of your choice (Modal, Hugging
  Face, RunPod, Vast.ai, local Docker). The scheduler skips the others.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path

from neocompute.core.workload import DEFAULT_IGNORE, ImageSpec, Mount, host_python_version

PYTHON_SOURCE_ROOT = "/neocompute/pysrc"


def _flatten(items: Sequence[str | Iterable[str]]) -> list[str]:
    flat: list[str] = []
    for item in items:
        flat.extend([item] if isinstance(item, str) else item)
    return [i for i in flat if i]


def read_requirements(path: str | os.PathLike[str]) -> list[str]:
    """Requirement lines of a requirements file, following ``-r other.txt``. Options lines are left out."""
    path = Path(path)
    found: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r ", "--requirement ")):
            found += read_requirements(path.parent / line.split(None, 1)[1])
        elif line.startswith("-"):
            continue  # -e, --index-url, ...: not something a requirement list can carry
        else:
            found.append(line)
    return found


def read_pyproject(path: str | os.PathLike[str], optional_dependencies: Iterable[str] = ()) -> list[str]:
    import tomllib

    with open(path, "rb") as f:
        project = tomllib.load(f).get("project", {})
    deps = list(project.get("dependencies", []))
    extras = project.get("optional-dependencies", {})
    for name in optional_dependencies:
        if name not in extras:
            raise KeyError(f"{path} has no optional dependency group {name!r}")
        deps += extras[name]
    return deps


class Image:
    def __init__(self, spec: ImageSpec | None = None) -> None:
        self.spec = spec or ImageSpec()

    def __repr__(self) -> str:
        return f"Image({self.spec!r})"

    # Starting points

    @classmethod
    def python(cls, version: str | None = None) -> Image:
        """A Python image. Defaults to the client's version, which by-value pickling needs."""
        return cls(ImageSpec(python_version=version or host_python_version()))

    @classmethod
    def debian_slim(cls, python_version: str | None = None, *, force_build: bool = False) -> Image:
        """The same as ``Image.python``: a plain Python environment."""
        return cls.python(python_version)

    @classmethod
    def from_registry(cls, tag: str, *, add_python: str | None = None, secret: object = None, force_build: bool = False) -> Image:
        """Start from a container image, e.g. ``"nvidia/cuda:12.4.1-devel-ubuntu22.04"``.

        The image needs Python of the client's minor version (by-value pickles depend on it). Modal adds
        it when ``add_python`` is given; elsewhere the image must already have it.
        """
        if secret is not None:
            raise NotImplementedError("Private registry images (secret=) are not supported yet")
        version = add_python or host_python_version()
        if ".".join(version.split(".")[:2]) != host_python_version():
            raise ValueError(f"The image's Python ({version}) must match this one ({host_python_version()})")
        return cls(ImageSpec(python_version=version, base_image=tag))

    def _with(self, **changes: object) -> Image:
        return type(self)(self.spec.model_copy(update=changes))

    # Packages

    def pip_install(self, *packages: str | Iterable[str], **options: object) -> Image:
        if options:
            raise NotImplementedError(f"pip options are not supported: {', '.join(options)} (put the index in a requirement URL instead)")
        return self._with(pip_packages=(*self.spec.pip_packages, *_flatten(packages)))

    def uv_pip_install(self, *packages: str | Iterable[str], **options: object) -> Image:
        """Like ``pip_install``, installed with uv where the machine has it (Modal always does)."""
        return self.pip_install(*packages, **options)._with(use_uv=True)

    def pip_install_from_requirements(self, requirements_txt: str | os.PathLike[str], **options: object) -> Image:
        return self.pip_install(read_requirements(requirements_txt), **options)

    def pip_install_from_pyproject(
        self, pyproject_toml: str | os.PathLike[str], *, optional_dependencies: Iterable[str] = (), **options: object
    ) -> Image:
        return self.pip_install(read_pyproject(pyproject_toml, optional_dependencies), **options)

    def apt_install(self, *packages: str | Iterable[str]) -> Image:
        """Debian packages, installed with apt-get (as root, or with ``sudo -n``) once per machine."""
        flat = _flatten(packages)
        bad = [p for p in flat if not re.fullmatch(r"[A-Za-z0-9.+:=~_-]+", p)]
        if bad:
            raise ValueError(f"Not apt package names: {bad}")
        return self._with(apt_packages=(*self.spec.apt_packages, *flat))

    def run_commands(self, *commands: str | Iterable[str], secrets: object = None, gpu: object = None) -> Image:
        """Shell commands run once per machine, before pip installs, as root (or with ``sudo -n``)."""
        if secrets or gpu:
            raise NotImplementedError("run_commands(secrets=..., gpu=...) is not supported")
        return self._with(commands=(*self.spec.commands, *_flatten(commands)))

    # Environment

    def env(self, variables: Mapping[str, str]) -> Image:
        return self._with(env={**self.spec.env, **{k: str(v) for k, v in variables.items()}})

    def workdir(self, path: str) -> Image:
        """The directory calls start in (made if missing)."""
        if not path.startswith("/"):
            raise ValueError(f"workdir must be an absolute path: {path!r}")
        return self._with(workdir=path)

    # Local files

    def add_local_dir(
        self,
        local_path: str | os.PathLike[str],
        remote_path: str,
        *,
        ignore: Iterable[str] = DEFAULT_IGNORE,
        copy: bool = False,
    ) -> Image:
        """Snapshot a local directory into the image at ``remote_path`` when the job is submitted."""
        source = Path(local_path).expanduser().resolve()
        if not source.is_dir():
            raise NotADirectoryError(f"Not a directory: {local_path}")
        mount = Mount(source=str(source), target=remote_path, is_dir=True, ignore=tuple(ignore))
        return self._with(mounts=(*self.spec.mounts, mount))

    def add_local_file(self, local_path: str | os.PathLike[str], remote_path: str, *, copy: bool = False) -> Image:
        source = Path(local_path).expanduser().resolve()
        if not source.is_file():
            raise FileNotFoundError(f"Not a file: {local_path}")
        mount = Mount(source=str(source), target=remote_path, is_dir=False, ignore=())
        return self._with(mounts=(*self.spec.mounts, mount))

    def add_local_python_source(self, *modules: str, ignore: Iterable[str] = DEFAULT_IGNORE, copy: bool = False) -> Image:
        """Ship local modules or packages (found by import name) so jobs can import them.

        Your own modules that your functions use are pickled with them already; this is for code that is
        imported by name, e.g. a package of helpers your functions import inside their body.
        """
        mounts = list(self.spec.mounts)
        for name in modules:
            top = name.split(".")[0]  # a package ships whole
            spec = importlib.util.find_spec(top)
            if spec is None or (spec.origin is None and not spec.submodule_search_locations):
                raise ModuleNotFoundError(f"No module named {top!r} here")
            if spec.submodule_search_locations:
                path = Path(next(iter(spec.submodule_search_locations)))
                mounts.append(Mount(source=str(path), target=f"{PYTHON_SOURCE_ROOT}/{top}", is_dir=True, ignore=tuple(ignore), python_path=True))
            else:
                path = Path(str(spec.origin))
                mounts.append(Mount(source=str(path), target=f"{PYTHON_SOURCE_ROOT}/{path.name}", is_dir=False, python_path=True))
        return self._with(mounts=tuple(mounts))

    # Imports that exist only remotely

    @contextlib.contextmanager
    def imports(self) -> Iterator[None]:
        """``with image.imports(): import torch``: import errors are ignored here, but not inside jobs."""
        from neocompute.runtime import context

        try:
            yield
        except ImportError:
            if context.current() is not None:
                raise
