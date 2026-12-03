from __future__ import annotations

import pytest

import neocompute
from neocompute.config import reset_config


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Give every test its own state directory and default config."""
    for var in ("NEOCOMPUTE_PROVIDER", "NEOCOMPUTE_FREE_ONLY", "NEOCOMPUTE_STATE_DIR"):
        monkeypatch.delenv(var, raising=False)
    reset_config()
    neocompute.configure(state_dir=tmp_path / "state", poll_interval=0.1)
    yield tmp_path / "state"
    reset_config()
