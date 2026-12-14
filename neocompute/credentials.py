"""Saving provider credentials where each provider's own SDK looks for them.

From Python::

    nc.login("huggingface", token="hf_...")
    nc.login("kaggle", token="KGAT_...")          # or username=..., key=... (legacy kaggle.json)
    nc.login("lightning", api_key="lit_sa_...")
    nc.login("thunder", token="...")
    nc.login("runpod", api_key="...")
    nc.login("vast", api_key="...")
    nc.login("ssh", host="user@192.168.1.20", password="...")  # password optional: keys work too

From the shell, ``ncpt login <provider>`` asks for the same values.

Credentials go where the provider's SDK reads them, so its own CLI sees
them too:

* Hugging Face: the token file of ``huggingface_hub`` (checked with the
  Hub before it is saved).
* Kaggle: ``~/.kaggle/access_token``, or ``~/.kaggle/kaggle.json`` for a
  legacy username and key.
* Thunder Compute: ``~/.thunder/token``.
* Vast.ai: ``~/.config/vastai/vast_api_key``, where the ``vastai`` CLI reads it.
* Lightning AI: its SDK reads API keys only from ``LIGHTNING_API_KEY``, so
  the key is kept in ``<state_dir>/credentials.json`` and set in the
  environment when the provider is used.
* RunPod: its API takes the key directly, so it is kept in
  ``<state_dir>/credentials.json``.
* SSH (a machine of your own): the address, user and optional password are
  kept in ``<state_dir>/credentials.json``.

Modal, Google Cloud and Colab sign in through their own tools (a browser
flow), so ``login`` only says what to run. Every file written is readable
by you alone (mode 0600).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from neocompute.config import get_config
from neocompute.errors import ConfigError

__all__ = ["Field", "LoginMethod", "LoginResult", "logged_in", "login", "login_methods", "stored_credentials"]


@dataclass(frozen=True)
class Field:
    name: str
    prompt: str
    secret: bool = True
    optional: bool = False  # may be left empty


@dataclass(frozen=True)
class LoginMethod:
    provider: str
    fields: tuple[Field, ...] = ()
    url: str | None = None  # where to get the values
    instructions: str | None = None  # set for providers that sign in through their own tool
    command: str | None = None  # that tool's sign-in command
    alternatives: tuple[tuple[str, ...], ...] = ()  # other accepted field sets (Python only)


@dataclass(frozen=True)
class LoginResult:
    provider: str
    message: str
    saved_to: str | None = None


@dataclass
class _Provider:
    method: LoginMethod
    save: Callable[[dict[str, str]], LoginResult] | None = None
    present: Callable[[], str | None] = field(default=lambda: None)  # where credentials were found, or None


# Files


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _credentials_file() -> Path:
    return get_config().state_dir / "credentials.json"


def stored_credentials(provider: str) -> dict[str, str]:
    """Values ``login`` kept for ``provider`` in ``<state_dir>/credentials.json`` (only providers whose SDK has no file)."""
    try:
        data = json.loads(_credentials_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    value = data.get(provider)
    return dict(value) if isinstance(value, dict) else {}


def _store(provider: str, values: dict[str, str]) -> Path:
    path = _credentials_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[provider] = values
    _write_private(path, json.dumps(data, indent=2) + "\n")
    return path


# Hugging Face


def _hf_save(values: dict[str, str]) -> LoginResult:
    try:
        import huggingface_hub
        from huggingface_hub import constants
    except ImportError as exc:
        raise ConfigError("huggingface_hub is not installed (pip install 'neocompute[huggingface]')") from exc
    try:
        user = huggingface_hub.whoami(token=values["token"])
    except Exception as exc:
        raise ConfigError(f"Hugging Face rejected the token: {exc}") from exc
    huggingface_hub.login(token=values["token"], add_to_git_credential=False)
    name = user.get("name") if isinstance(user, dict) else None
    return LoginResult("huggingface", f"Logged in to Hugging Face{f' as {name}' if name else ''}.", str(constants.HF_TOKEN_PATH))


def _hf_present() -> str | None:
    try:
        from huggingface_hub import get_token
    except ImportError:
        return None
    if os.environ.get("HF_TOKEN"):
        return "HF_TOKEN"
    return "huggingface_hub token" if get_token() else None


# Kaggle


def _kaggle_save(values: dict[str, str]) -> LoginResult:
    token = values.get("token", "").strip()
    if token.startswith("{"):  # the contents of a downloaded kaggle.json
        try:
            parsed = json.loads(token)
            values = {"username": str(parsed["username"]), "key": str(parsed["key"])}
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError("That looks like kaggle.json but has no 'username' and 'key'") from exc
    home = Path.home() / ".kaggle"
    if "username" in values:
        path = home / "kaggle.json"
        _write_private(path, json.dumps({"username": values["username"], "key": values["key"]}))
    else:
        path = home / "access_token"
        _write_private(path, token + "\n")
    return LoginResult("kaggle", "Saved the Kaggle credentials.", str(path))


def _kaggle_present() -> str | None:
    from neocompute.providers.kaggle import _credentials_present

    return "Kaggle credentials" if _credentials_present() else None


# Lightning


def _lightning_save(values: dict[str, str]) -> LoginResult:
    path = _store("lightning", {"api_key": values["api_key"]})
    os.environ["LIGHTNING_API_KEY"] = values["api_key"]
    return LoginResult("lightning", "Saved the Lightning API key (set as LIGHTNING_API_KEY when neocompute uses Lightning).", str(path))


def load_lightning_key() -> None:
    """Put a key saved by ``login`` into ``LIGHTNING_API_KEY`` unless something else is set."""
    if any(os.environ.get(k) for k in ("LIGHTNING_API_KEY", "LIGHTNING_AUTH_TOKEN", "LIGHTNING_AUTH_TOKEN_FILE")):
        return
    key = stored_credentials("lightning").get("api_key")
    if key:
        os.environ["LIGHTNING_API_KEY"] = key


def _lightning_present() -> str | None:
    from neocompute.providers.lightning import _credentials_present

    if stored_credentials("lightning").get("api_key"):
        return "neocompute credentials file"
    return "Lightning credentials" if _credentials_present() else None


# Thunder


def _thunder_save(values: dict[str, str]) -> LoginResult:
    path = Path.home() / ".thunder" / "token"
    _write_private(path, values["token"])
    return LoginResult("thunder", "Saved the Thunder Compute token.", str(path))


def _thunder_present() -> str | None:
    if os.environ.get("TNR_API_TOKEN"):
        return "TNR_API_TOKEN"
    return "~/.thunder/token" if (Path.home() / ".thunder" / "token").exists() else None


# RunPod


def _runpod_save(values: dict[str, str]) -> LoginResult:
    path = _store("runpod", {"api_key": values["api_key"]})
    return LoginResult("runpod", "Saved the RunPod API key.", str(path))


def _runpod_present() -> str | None:
    if os.environ.get("RUNPOD_API_KEY"):
        return "RUNPOD_API_KEY"
    return "neocompute credentials file" if stored_credentials("runpod").get("api_key") else None


# Vast.ai


def _vast_save(values: dict[str, str]) -> LoginResult:
    from neocompute.providers.vast import key_file

    path = key_file()
    _write_private(path, values["api_key"])
    return LoginResult("vast", "Saved the Vast.ai API key (the vastai CLI uses it too).", str(path))


def _vast_present() -> str | None:
    from neocompute.providers.vast import key_file

    if os.environ.get("VAST_API_KEY"):
        return "VAST_API_KEY"
    if key_file().exists():
        return "~/.config/vastai/vast_api_key"
    return "~/.vast_api_key" if (Path.home() / ".vast_api_key").exists() else None


# SSH


def _ssh_save(values: dict[str, str]) -> LoginResult:
    path = _store("ssh", values)
    who = f"{values['user']}@" if values.get("user") else ""
    auth = "password" if values.get("password") else "your SSH keys"
    return LoginResult("ssh", f"Saved the SSH machine {who}{values['host']} (login with {auth}).", str(path))


def _ssh_present() -> str | None:
    if os.environ.get("NEOCOMPUTE_SSH_HOST"):
        return "NEOCOMPUTE_SSH_HOST"
    return "neocompute credentials file" if stored_credentials("ssh").get("host") else None


# Sign-in through the provider's own tool


def _modal_present() -> str | None:
    if os.environ.get("MODAL_TOKEN_ID") and os.environ.get("MODAL_TOKEN_SECRET"):
        return "MODAL_TOKEN_ID"
    path = Path(os.environ.get("MODAL_CONFIG_PATH", "~/.modal.toml")).expanduser()
    return str(path) if path.exists() else None


def _gcp_present() -> str | None:
    from neocompute.providers.gcp import _adc_present

    return "application default credentials" if _adc_present() else None


def _colab_present() -> str | None:
    return None  # the Colab CLI keeps its sign-in to itself; `ncpt providers` checks the CLI is there


_PROVIDERS: dict[str, _Provider] = {
    "local": _Provider(LoginMethod("local", instructions="The local provider needs no login.", command="-"), present=lambda: "not needed"),
    "huggingface": _Provider(
        LoginMethod(
            "huggingface",
            (Field("token", "Hugging Face access token"),),
            url="https://huggingface.co/settings/tokens",
        ),
        _hf_save,
        _hf_present,
    ),
    "kaggle": _Provider(
        LoginMethod(
            "kaggle",
            (Field("token", "Kaggle API token (or the contents of kaggle.json)"),),
            url="https://www.kaggle.com/settings/api",
            alternatives=(("username", "key"),),
        ),
        _kaggle_save,
        _kaggle_present,
    ),
    "lightning": _Provider(
        LoginMethod(
            "lightning",
            (Field("api_key", "Lightning service-account API key (lit_sa_...)"),),
            url="https://lightning.ai (Settings > Keys), or run `lightning login` to sign in with a browser instead",
        ),
        _lightning_save,
        _lightning_present,
    ),
    "thunder": _Provider(
        LoginMethod(
            "thunder",
            (Field("token", "Thunder Compute API token"),),
            url="https://console.thundercompute.com (Settings > API tokens)",
        ),
        _thunder_save,
        _thunder_present,
    ),
    "runpod": _Provider(
        LoginMethod("runpod", (Field("api_key", "RunPod API key"),), url="https://console.runpod.io/user/settings (API Keys)"),
        _runpod_save,
        _runpod_present,
    ),
    "vast": _Provider(
        LoginMethod("vast", (Field("api_key", "Vast.ai API key"),), url="https://cloud.vast.ai/manage-keys/"),
        _vast_save,
        _vast_present,
    ),
    "ssh": _Provider(
        LoginMethod(
            "ssh",
            (
                Field("host", "Machine address (host, user@host, host:port or an ~/.ssh/config alias)", secret=False),
                Field("user", "SSH user (empty: from the address or ~/.ssh/config)", secret=False, optional=True),
                Field("password", "SSH password (empty: use your SSH keys)", optional=True),
            ),
        ),
        _ssh_save,
        _ssh_present,
    ),
    "modal": _Provider(
        LoginMethod("modal", instructions="Modal signs in with its own command: run `modal token new`.", command="modal token new"),
        present=_modal_present,
    ),
    "gcp": _Provider(
        LoginMethod(
            "gcp",
            instructions=(
                "Google Cloud uses application default credentials: run "
                "`gcloud auth application-default login`, then set the project with the "
                "'project' option under [providers.gcp] or GOOGLE_CLOUD_PROJECT."
            ),
            command="gcloud auth application-default login",
        ),
        present=_gcp_present,
    ),
    "colab": _Provider(
        LoginMethod(
            "colab",
            instructions=(
                "Colab signs in through its CLI: install it (`uv tool install google-colab-cli`), "
                "then run `colab usage` and finish the browser sign-in."
            ),
            command="colab usage",
        ),
        present=_colab_present,
    ),
}


def _entry(provider: str) -> _Provider:
    try:
        return _PROVIDERS[provider]
    except KeyError:
        raise ValueError(f"Unknown provider {provider!r}; expected one of: {', '.join(_PROVIDERS)}") from None


def login_methods() -> dict[str, LoginMethod]:
    """How each provider logs in: the values to give, or what to run instead."""
    return {name: p.method for name, p in _PROVIDERS.items()}


def logged_in(provider: str) -> str | None:
    """Where credentials for ``provider`` were found on this machine, or ``None``."""
    try:
        return _entry(provider).present()
    except Exception:
        return None


def login(provider: str, **credentials: str) -> LoginResult:
    """Save credentials for ``provider`` where its SDK reads them.

    Each provider takes keyword arguments named after its fields
    (``login_methods()[provider].fields``). Providers that sign in through
    their own tool (Modal, Google Cloud, Colab) raise ``ConfigError`` saying
    what to run.
    """
    entry = _entry(provider)
    method = entry.method
    if entry.save is None:
        if provider == "local" and not credentials:
            return LoginResult(provider, method.instructions or "")
        raise ConfigError(method.instructions or f"{provider} has no login")
    values = {k: str(v).strip() for k, v in credentials.items() if v is not None}
    optional = {f.name for f in method.fields if f.optional}
    values = {k: v for k, v in values.items() if v or k not in optional}  # an empty optional field is left out
    accepted = [tuple(f.name for f in method.fields), *method.alternatives]
    given = set(values)
    required = {f.name for f in method.fields if not f.optional}
    if not (required <= given <= {f.name for f in method.fields}) and not any(given == set(names) for names in accepted):
        unknown = given - {n for names in accepted for n in names}
        if unknown:
            raise TypeError(f"{provider} login got unexpected {', '.join(sorted(unknown))}")
        options = " or ".join("(" + ", ".join(names) + ")" for names in accepted)
        raise ValueError(f"{provider} login needs {options}")
    empty = [k for k, v in values.items() if not v]
    if empty:
        raise ValueError(f"{provider} login got an empty {', '.join(empty)}")
    return entry.save(values)


# Credentials for a detached run, whose script uses your providers from another machine


@dataclass(frozen=True)
class Portable:
    env: dict[str, str] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    """Path (``~/...``) -> text, for what an SDK reads only from a file."""


def _env(*names: str) -> dict[str, str]:
    return {n: os.environ[n] for n in names if os.environ.get(n)}


def _first_file(*paths: str) -> str | None:
    for path in paths:
        try:
            return Path(path).expanduser().read_text(encoding="utf-8").strip() or None
        except OSError:
            continue
    return None


def _modal_portable() -> Portable | None:
    env = _env("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
    if len(env) == 2:
        return Portable(env)
    import tomllib

    profiles = tomllib.loads(_first_file(os.environ.get("MODAL_CONFIG_PATH", "~/.modal.toml")) or "")
    wanted = os.environ.get("MODAL_PROFILE")
    found = profiles.get(wanted) if wanted else next((p for p in profiles.values() if p.get("active")), None)
    found = found or (next(iter(profiles.values())) if len(profiles) == 1 else None)
    if not found or not found.get("token_id"):
        return None
    return Portable({"MODAL_TOKEN_ID": found["token_id"], "MODAL_TOKEN_SECRET": found["token_secret"]})


def _hf_portable() -> Portable | None:
    from huggingface_hub import get_token

    token = get_token()
    return Portable({"HF_TOKEN": token}) if token else None


def _key_portable(name: str, value: str | None) -> Portable | None:
    value = os.environ.get(name) or value
    return Portable({name: value}) if value else None


def _lightning_portable() -> Portable | None:
    load_lightning_key()
    env = _env("LIGHTNING_API_KEY", "LIGHTNING_AUTH_TOKEN", "LIGHTNING_USER_ID")
    if env:
        return Portable(env)
    signed_in = _first_file("~/.lightning/credentials.json")
    return Portable(files={"~/.lightning/credentials.json": signed_in}) if signed_in else None


def _kaggle_portable() -> Portable | None:
    env = _env("KAGGLE_API_TOKEN") or _env("KAGGLE_USERNAME", "KAGGLE_KEY")
    if env:
        return Portable(env)
    token = _first_file("~/.kaggle/access_token", "~/.kaggle/access_token.txt")
    if token:
        return Portable({"KAGGLE_API_TOKEN": token})
    legacy = _first_file("~/.kaggle/kaggle.json")
    return Portable(files={"~/.kaggle/kaggle.json": legacy}) if legacy else None


def _ssh_portable() -> Portable | None:
    from neocompute.providers.ssh import settings

    values = settings(get_config().providers.get("ssh", {}))
    if not values.get("host") or not values.get("password"):
        return None
    return Portable({f"NEOCOMPUTE_SSH_{k.upper()}": str(values[k]) for k in ("host", "user", "port", "password") if values.get(k)})


_PORTABLE: dict[str, Callable[[], Portable | None]] = {
    "modal": _modal_portable,
    "huggingface": _hf_portable,
    "runpod": lambda: _key_portable("RUNPOD_API_KEY", stored_credentials("runpod").get("api_key")),
    "vast": lambda: _key_portable("VAST_API_KEY", _first_file("~/.config/vastai/vast_api_key", "~/.vast_api_key")),
    "thunder": lambda: _key_portable("TNR_API_TOKEN", _first_file("~/.thunder/token")),
    "lightning": _lightning_portable,
    "kaggle": _kaggle_portable,
    "ssh": _ssh_portable,
}
_NOT_PORTABLE = {
    "colab": "its browser sign-in stays on this machine",
    "gcp": "your Google sign-in stays on this machine",
    "ssh": "your SSH keys stay on this machine (a password login can be used)",
}


def portable(provider: str) -> Portable | str:
    """What another machine needs to use ``provider`` as you, or why it can't."""
    try:
        found = _PORTABLE[provider]() if provider in _PORTABLE else None
    except Exception as exc:
        return f"could not read its credentials: {exc}"
    return found or _NOT_PORTABLE.get(provider, "its credentials could not be read")
