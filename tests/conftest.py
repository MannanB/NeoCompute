from __future__ import annotations

import pytest

import neocompute
from neocompute.config import reset_config
from neocompute.runtime import context


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Give every test its own state directory and default config."""
    for var in (
        "NEOCOMPUTE_PROVIDER",
        "NEOCOMPUTE_FREE_ONLY",
        "NEOCOMPUTE_STATE_DIR",
        "NEOCOMPUTE_HOME",
        "NEOCOMPUTE_STORAGE",
        "NEOCOMPUTE_SPOT",
        "NEOCOMPUTE_CONTEXT",
        "NEOCOMPUTE_PATH_MAP",
        "NEOCOMPUTE_CLIENT_CONFIG",
        "NEOCOMPUTE_TUNNEL_COMMAND",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NEOCOMPUTE_CONFIG", str(tmp_path / "no-config.toml"))  # never the user's real file
    context.reset()
    reset_config()
    # auto_providers is pinned so no test reaches real Modal / Hugging Face / Kaggle accounts.
    neocompute.configure(state_dir=tmp_path / "state", poll_interval=0.1, auto_providers=["local"])
    yield tmp_path / "state"
    context.reset()
    reset_config()


@pytest.fixture
def remote_home(tmp_path, monkeypatch):
    """A home that fake "remote" providers (which really run on this machine) can reach.

    Remote providers refuse to run without a home their jobs can reach, so every fake of one needs this.
    """
    from neocompute.storage.local import LocalStorage

    monkeypatch.setattr(LocalStorage, "remote_accessible", True)
    path = tmp_path / "home"
    neocompute.configure(home=str(path))
    return path
