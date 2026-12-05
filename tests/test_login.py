"""`nc.login` and `ncpt login`: credentials land where each provider's SDK reads them."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

import neocompute as nc
from neocompute import credentials as lg
from neocompute.cli import app as cli_app
from neocompute.config import get_config
from neocompute.errors import ConfigError

runner = CliRunner()

_ENV = (
    "HF_TOKEN",
    "KAGGLE_API_TOKEN",
    "KAGGLE_USERNAME",
    "KAGGLE_KEY",
    "KAGGLE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "LIGHTNING_API_KEY",
    "LIGHTNING_AUTH_TOKEN",
    "LIGHTNING_AUTH_TOKEN_FILE",
    "LIGHTNING_CREDENTIAL_PATH",
    "TNR_API_TOKEN",
    "RUNPOD_API_KEY",
    "VAST_API_KEY",
    "MODAL_TOKEN_ID",
    "MODAL_TOKEN_SECRET",
    "MODAL_CONFIG_PATH",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "CLOUDSDK_CONFIG",
)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """A fresh HOME and no credential variables; every variable is restored afterwards, even ones login sets."""
    for var in _ENV:
        monkeypatch.setenv(var, "x")  # recorded, so a value login sets is undone too
        monkeypatch.delenv(var)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # what Path.home() and ~ use on Windows
    # Never let a test write next to real credentials.
    assert Path.home() == home and Path("~").expanduser() == home
    return home


def private(path) -> bool:
    if os.name == "nt":  # no POSIX modes; the user profile's own permissions keep it private
        return path.is_file()
    return stat.S_IMODE(path.stat().st_mode) == 0o600


def cli(*args: str, input: str | None = None):
    return runner.invoke(cli_app, ["--state-dir", str(get_config().state_dir), *args], input=input)


# Python API


def test_kaggle_token(home):
    result = nc.login("kaggle", token=" KGAT_abc \n")
    path = home / ".kaggle" / "access_token"
    assert result.saved_to == str(path)
    assert path.read_text() == "KGAT_abc\n" and private(path)
    assert lg.logged_in("kaggle")


def test_kaggle_legacy_username_and_key(home):
    nc.login("kaggle", username="me", key="k123")
    path = home / ".kaggle" / "kaggle.json"
    assert json.loads(path.read_text()) == {"username": "me", "key": "k123"} and private(path)


def test_kaggle_pasted_kaggle_json(home):
    nc.login("kaggle", token='{"username": "me", "key": "k123"}')
    assert json.loads((home / ".kaggle" / "kaggle.json").read_text()) == {"username": "me", "key": "k123"}
    assert not (home / ".kaggle" / "access_token").exists()
    with pytest.raises(ValueError, match="kaggle.json"):
        nc.login("kaggle", token='{"user": "me"}')


def test_thunder_token(home):
    nc.login("thunder", token="tnr-secret")
    path = home / ".thunder" / "token"
    assert path.read_text() == "tnr-secret" and private(path)
    from neocompute.providers.thunder import _token_from_disk

    assert _token_from_disk() == "tnr-secret"


def test_runpod_and_vast_keys(home):
    from neocompute.providers import provider_availability
    from neocompute.providers.runpod import _api_key as runpod_key
    from neocompute.providers.vast import _api_key as vast_key

    assert "ncpt login runpod" in provider_availability("runpod")
    assert lg.logged_in("vast") is None
    nc.login("runpod", api_key="rp-secret")
    assert runpod_key() == "rp-secret" and lg.logged_in("runpod") == "neocompute credentials file"
    nc.login("vast", api_key="vast-secret")
    path = home / ".config" / "vastai" / "vast_api_key"  # where the vastai CLI reads it
    assert path.read_text() == "vast-secret" and private(path)
    assert vast_key() == "vast-secret" and lg.logged_in("vast") == "~/.config/vastai/vast_api_key"


def test_lightning_key_is_stored_and_loaded(home):
    from neocompute.providers.lightning import _credentials_present

    assert not _credentials_present()
    result = nc.login("lightning", api_key="lit_sa_123")
    path = get_config().state_dir / "credentials.json"
    assert result.saved_to == str(path) and private(path)
    assert json.loads(path.read_text()) == {"lightning": {"api_key": "lit_sa_123"}}
    assert lg.stored_credentials("lightning") == {"api_key": "lit_sa_123"}

    os.environ.pop("LIGHTNING_API_KEY")  # a new process: the key comes from the file
    assert _credentials_present()
    assert os.environ["LIGHTNING_API_KEY"] == "lit_sa_123"


def test_lightning_key_does_not_override_environment(monkeypatch):
    nc.login("lightning", api_key="lit_sa_saved")
    monkeypatch.setenv("LIGHTNING_API_KEY", "lit_sa_env")
    lg.load_lightning_key()
    assert os.environ["LIGHTNING_API_KEY"] == "lit_sa_env"
    monkeypatch.delenv("LIGHTNING_API_KEY")
    monkeypatch.setenv("LIGHTNING_AUTH_TOKEN", "jwt")
    lg.load_lightning_key()
    assert "LIGHTNING_API_KEY" not in os.environ


def test_credentials_file_keeps_other_providers():
    path = get_config().state_dir / "credentials.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"other": {"a": "b"}}))
    nc.login("lightning", api_key="lit_sa_1")
    assert json.loads(path.read_text()) == {"other": {"a": "b"}, "lightning": {"api_key": "lit_sa_1"}}


def test_huggingface_validates_then_saves(monkeypatch):
    import huggingface_hub

    calls = []
    monkeypatch.setattr(huggingface_hub, "whoami", lambda token: calls.append(("whoami", token)) or {"name": "ada"})
    monkeypatch.setattr(huggingface_hub, "login", lambda token, add_to_git_credential: calls.append(("login", token, add_to_git_credential)))
    result = nc.login("huggingface", token="hf_abc")
    assert calls == [("whoami", "hf_abc"), ("login", "hf_abc", False)]
    assert "ada" in result.message


def test_huggingface_rejected_token_is_not_saved(monkeypatch):
    import huggingface_hub

    def whoami(token):
        raise RuntimeError("401 Unauthorized")

    saved = []
    monkeypatch.setattr(huggingface_hub, "whoami", whoami)
    monkeypatch.setattr(huggingface_hub, "login", lambda **kw: saved.append(kw))
    with pytest.raises(ConfigError, match="rejected"):
        nc.login("huggingface", token="hf_bad")
    assert saved == []


@pytest.mark.parametrize(("provider", "says"), [("modal", "modal token new"), ("gcp", "gcloud auth application-default login"), ("colab", "colab usage")])
def test_own_tool_providers_say_what_to_run(provider, says):
    with pytest.raises(ConfigError, match=says):
        nc.login(provider)
    with pytest.raises(ConfigError, match=says):
        nc.login(provider, token="anything")


def test_local_needs_nothing():
    assert "no login" in nc.login("local").message


def test_bad_arguments(home):
    with pytest.raises(ValueError, match="Unknown provider"):
        nc.login("nope", token="x")
    with pytest.raises(ValueError, match=r"needs \(token\) or \(username, key\)"):
        nc.login("kaggle")
    with pytest.raises(ValueError, match="needs"):
        nc.login("kaggle", username="me")  # half of the legacy pair
    with pytest.raises(TypeError, match="unexpected api_key"):
        nc.login("thunder", api_key="x")
    with pytest.raises(ValueError, match="empty token"):
        nc.login("thunder", token="   ")
    assert not (home / ".thunder").exists()


def test_existing_credentials_are_detected(home, monkeypatch):
    assert lg.logged_in("modal") is None
    (home / ".modal.toml").write_text("[default]\n")
    assert lg.logged_in("modal") == str(home / ".modal.toml")
    monkeypatch.setenv("TNR_API_TOKEN", "t")
    assert lg.logged_in("thunder") == "TNR_API_TOKEN"
    assert lg.logged_in("nope") is None


# CLI


def test_cli_login_prompts_and_saves(home):
    result = cli("login", "thunder", input="tnr-pasted\n")
    assert result.exit_code == 0, result.output
    assert "API token" in result.output and "tnr-pasted" not in result.output  # hidden input
    assert (home / ".thunder" / "token").read_text() == "tnr-pasted"


def test_cli_login_asks_before_replacing(home):
    nc.login("thunder", token="old")
    result = cli("login", "thunder", input="n\n")
    assert result.exit_code == 1 and "Replace" in result.output
    assert (home / ".thunder" / "token").read_text() == "old"
    result = cli("login", "thunder", input="y\nnew\n")
    assert result.exit_code == 0, result.output
    assert (home / ".thunder" / "token").read_text() == "new"
    assert cli("login", "thunder", "--force", input="newer\n").exit_code == 0
    assert (home / ".thunder" / "token").read_text() == "newer"


def test_cli_login_kaggle_reports_when_still_unusable(home, monkeypatch):
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "kaggle" else real(name, *a))
    result = cli("login", "kaggle", input="KGAT_x\n")
    assert result.exit_code == 0, result.output
    assert (home / ".kaggle" / "access_token").read_text() == "KGAT_x\n"
    assert "not usable yet" in result.output and "not installed" in result.output


def test_cli_login_modal_only_instructs(home):
    result = cli("login", "modal")
    assert result.exit_code == 0 and "modal token new" in result.output
    assert "[providers.gcp]" in cli("login", "gcp").output
    assert list(home.iterdir()) == []


def test_cli_login_error_and_overview(home):
    result = cli("login", "nope")
    assert result.exit_code == 1 and "Unknown provider" in result.output
    nc.login("thunder", token="t")
    result = cli("login")
    assert result.exit_code == 0
    for name in ("huggingface", "kaggle", "lightning", "thunder", "modal", "gcp", "colab"):
        assert name in result.output
    assert "~/.thunder/token" in result.output


def test_cli_login_empty_value_fails(home):
    result = cli("login", "lightning", input=" \n")
    # typer re-prompts on an empty answer; a blank of spaces reaches login and is refused
    assert result.exit_code == 1 and "empty api_key" in result.output
