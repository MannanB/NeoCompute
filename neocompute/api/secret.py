"""Secrets: environment variables a job needs but that must never be written down in plain text.

::

    @app.function(secrets=[nc.Secret.from_name("openai"), nc.Secret.from_env("HF_TOKEN")])
    def f(): ...

Their values reach the job through the provider's own secret mechanism (a Modal
Secret, a Hugging Face job secret, an encrypted blob for Kaggle, the process
environment elsewhere), never through job files, the job database or the home.

Named secrets are kept on this machine in ``<state_dir>/secrets.json`` (readable
only by you), made with ``ncpt secret create NAME KEY=VALUE ...`` or
``Secret.create``. A named secret is looked up when a call is submitted, so
``FunctionCall.from_id`` in a new process can still move the call elsewhere.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from neocompute.config import get_config
from neocompute.errors import ConfigError

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _file() -> Path:
    return get_config().state_dir / "secrets.json"


def _read_all() -> dict[str, dict[str, str]]:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: dict(v) for k, v in data.items() if isinstance(v, dict)}


def _write_all(data: dict[str, dict[str, str]]) -> None:
    from neocompute.credentials import _write_private

    _write_private(_file(), json.dumps(data, indent=2, sort_keys=True) + "\n")


def _check_keys(values: Mapping[str, str]) -> dict[str, str]:
    bad = [k for k in values if not _KEY.match(k)]
    if bad:
        raise ValueError(f"Not valid environment variable names: {', '.join(map(repr, bad))}")
    return {k: str(v) for k, v in values.items()}


def parse_dotenv(text: str) -> dict[str, str]:
    """``KEY=VALUE`` lines; ``export``, comments, blank lines and quotes are handled."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


class Secret:
    """A set of environment variables for a job. Build one with a ``from_*`` constructor."""

    def __init__(self, values: Mapping[str, str] | None = None, *, name: str | None = None, required_keys: Iterable[str] = ()) -> None:
        self._values = _check_keys(values or {}) if name is None else None
        self.name = name
        self.required_keys = tuple(required_keys)

    def __repr__(self) -> str:
        if self.name is not None:
            return f"Secret.from_name({self.name!r})"
        return f"Secret(keys={sorted(self._values or {})})"

    @property
    def keys(self) -> list[str]:
        return sorted(self.resolve())

    def resolve(self) -> dict[str, str]:
        """The variables. A named secret is read now, so a change takes effect on the next call."""
        if self.name is None:
            return dict(self._values or {})
        stored = _read_all().get(self.name)
        if stored is None:
            raise ConfigError(
                f"No secret named {self.name!r} on this machine. Create it with: ncpt secret create {self.name} KEY=VALUE ..."
            )
        missing = [k for k in self.required_keys if k not in stored]
        if missing:
            raise ConfigError(f"Secret {self.name!r} lacks {', '.join(missing)}")
        return stored

    # Constructors

    @classmethod
    def from_dict(cls, values: Mapping[str, str | None] | None = None, **kwargs: str) -> Secret:
        """These values. ``None`` values are left out, as Modal does."""
        merged = {**(values or {}), **kwargs}
        return cls({k: v for k, v in merged.items() if v is not None})

    @classmethod
    def from_env(cls, *names: str, required: bool = True) -> Secret:
        """Variables of this process's environment, read now."""
        missing = [n for n in names if n not in os.environ]
        if missing and required:
            raise ConfigError(f"Not set in this environment: {', '.join(missing)}")
        return cls({n: os.environ[n] for n in names if n in os.environ})

    @classmethod
    def from_local_environ(cls, env_keys: Iterable[str]) -> Secret:
        """Modal's name for ``from_env``."""
        return cls.from_env(*env_keys)

    @classmethod
    def from_dotenv(cls, path: str | os.PathLike[str] | None = None, *, filename: str = ".env") -> Secret:
        """A ``.env`` file: ``path`` itself if it is a file, else ``filename`` in ``path`` (default: the current directory)."""
        target = Path(path or ".")
        if target.is_dir():
            target = target / filename
        if not target.is_file():
            raise FileNotFoundError(f"No dotenv file at {target}")
        return cls(parse_dotenv(target.read_text(encoding="utf-8")))

    @classmethod
    def from_name(cls, name: str, *, required_keys: Iterable[str] = (), environment_name: str | None = None) -> Secret:
        """A secret stored on this machine with ``ncpt secret create`` (``environment_name`` is accepted and ignored)."""
        if not _NAME.match(name):
            raise ValueError(f"Invalid secret name {name!r}")
        return cls(name=name, required_keys=required_keys)

    # Managing named secrets

    @staticmethod
    def create(name: str, values: Mapping[str, str], *, overwrite: bool = False) -> None:
        if not _NAME.match(name):
            raise ValueError(f"Invalid secret name {name!r}: use letters, digits, '.', '_' or '-'")
        data = _read_all()
        if name in data and not overwrite:
            raise ConfigError(f"Secret {name!r} exists; pass overwrite=True (ncpt secret create --force) to replace it")
        data[name] = _check_keys(values)
        _write_all(data)

    @staticmethod
    def list() -> dict[str, list[str]]:  # noqa: A003 - the obvious name
        """Stored secret names and their keys (never the values)."""
        return {name: sorted(values) for name, values in sorted(_read_all().items())}

    @staticmethod
    def delete(name: str) -> bool:
        data = _read_all()
        if data.pop(name, None) is None:
            return False
        _write_all(data)
        return True


def merge(secrets: Iterable[Secret]) -> dict[str, str]:
    """All variables of ``secrets``; later ones win."""
    merged: dict[str, str] = {}
    for secret in secrets:
        if not isinstance(secret, Secret):
            raise TypeError(f"secrets= takes nc.Secret objects, not {type(secret).__name__}")
        merged.update(secret.resolve())
    return merged
