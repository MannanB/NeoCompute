"""The command line, the config file and the dashboard server."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest
from typer.testing import CliRunner

import neocompute as nc
from neocompute import admin
from neocompute.cli import app as cli_app
from neocompute.config import get_config, load_config_file, reset_config
from neocompute.dashboard import make_server

app = nc.App("cli")
runner = CliRunner()


@app.function()
def double(x):
    print("doubling", x)
    return 2 * x


@app.function()
def broken():
    raise KeyError("nope")


@app.function()
def slow():
    time.sleep(60)


def cli(*args: str):
    state_dir = str(get_config().state_dir)
    result = runner.invoke(cli_app, ["--state-dir", state_dir, *args])
    return result


# Config file


def test_config_file_and_env_precedence(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('provider = "auto"\nfree_only = false\nmax_attempts = 5\n[providers.kaggle]\ngpu_hours_per_week = 20\n')
    monkeypatch.setenv("NEOCOMPUTE_CONFIG", str(path))
    monkeypatch.setenv("NEOCOMPUTE_FREE_ONLY", "1")
    assert load_config_file() == {"provider": "auto", "max_attempts": 5, "providers": {"kaggle": {"gpu_hours_per_week": 20}}}
    reset_config()
    config = get_config()
    assert config.provider == "auto" and config.free_only is True and config.max_attempts == 5


# CLI


def test_cli_basics():
    assert cli("version").stdout.startswith("neocompute ")
    assert "No jobs yet" in cli("jobs").stdout
    out = cli("providers").stdout
    assert "local" in out and "colab" in out and "unavailable" in out
    plan = json.loads(cli("plan", "--json").stdout)
    assert plan["candidates"][0]["provider"] == "local"
    assert json.loads(cli("config", "show").stdout)["free_only"] is True


def test_cli_jobs_status_logs_result():
    call = double.spawn(21)
    assert call.get(timeout=30) == 42
    with pytest.raises(KeyError):
        broken.remote()

    rows = json.loads(cli("jobs", "--json").stdout)
    assert [r["function"] for r in rows] == ["cli.broken", "cli.double"]
    assert rows[0]["state"] == "failed" and rows[0]["failure"] == "application"

    status = cli("status", call.call_id)
    assert status.exit_code == 0 and "succeeded" in status.stdout and call.job_id in status.stdout
    assert "doubling 21" in cli("logs", call.job_id).stdout
    assert "42" in cli("result", call.call_id).stdout
    missing = cli("status", "job-doesnotexist")
    assert missing.exit_code == 1


def test_cli_cancel_and_cleanup():
    call = slow.spawn()
    out = cli("cancel", call.job_id).stdout
    assert "cancelled" in out
    cleaned = cli("cleanup", "--older-than", "0", "--forget", "--yes")
    assert "Cleaned 1 job(s)" in cleaned.stdout
    assert "No jobs yet" in cli("jobs").stdout


def test_cli_volumes(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hi")
    assert "uploaded 1 files" in cli("volumes", "upload", "ds", str(src)).stdout
    assert "a.txt" in cli("volumes", "ls", "ds").stdout
    rows = json.loads(cli("volumes", "list", "--json").stdout)
    assert rows[0]["name"] == "ds" and rows[0]["files"] == 1 and rows[0]["bytes"] == 2
    assert "wrote 1 files" in cli("volumes", "download", "ds", str(tmp_path / "out")).stdout
    assert (tmp_path / "out" / "a.txt").read_text() == "hi"
    cli("volumes", "rm", "ds", "a.txt")
    assert "a.txt" not in cli("volumes", "ls", "ds").stdout
    cli("volumes", "delete", "ds", "--yes")
    assert "No volumes yet" in cli("volumes", "list").stdout


def test_config_init(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "config.toml"
    monkeypatch.setenv("NEOCOMPUTE_CONFIG", str(path))
    assert cli("config", "init").exit_code == 0
    assert load_config_file(path)["provider"] == "auto"
    assert cli("config", "init").exit_code == 1  # will not overwrite


def test_config_masks_credentials():
    nc.configure(providers={"thunder": {"token": "s3cret", "prices": {"t4": 1}}}, storage_options={"secret": "x"})
    data = admin.config_dict()
    assert data["providers"]["thunder"]["token"] == "***" and data["storage_options"]["secret"] == "***"
    assert data["providers"]["thunder"]["prices"] == {"t4": 1}


# Dashboard


@pytest.fixture
def server():
    srv = make_server(port=0, token="t0ken")
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(5)


def request(srv, path, *, token="t0ken", method="GET", host=None):
    port = srv.server_address[1]
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    if token:
        req.add_header("X-Neocompute-Token", token)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.status, res.headers, res.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.headers, exc.read()


def test_dashboard_page_and_security(server):
    status, headers, body = request(server, "/", token=None)
    assert status == 200 and b"<title>neocompute</title>" in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert request(server, "/api/jobs", token=None)[0] == 401
    assert request(server, "/api/jobs", token="wrong")[0] == 401
    assert request(server, "/api/jobs", host="evil.example:80")[0] == 403
    assert request(server, "/api/nope")[0] == 404
    assert server.url.endswith("/#token=t0ken")


def test_dashboard_api(server):
    call = double.spawn(5)
    call.get(timeout=30)
    with pytest.raises(KeyError):
        broken.remote()
    running = slow.spawn()

    summary = json.loads(request(server, "/api/summary")[2])
    assert summary["total_jobs"] == 3 and summary["by_state"]["succeeded"] == 1
    assert len(summary["daily"]) == 14 and summary["daily"][-1]["succeeded"] == 1

    jobs = json.loads(request(server, "/api/jobs?state=failed")[2])
    assert [j["function"] for j in jobs] == ["cli.broken"]
    detail = json.loads(request(server, f"/api/jobs/{jobs[0]['job_id']}")[2])
    assert detail["error"]["exc_type"] == "builtins.KeyError" and "nope" in detail["error"]["traceback"]
    assert json.loads(request(server, f"/api/jobs/{call.call_id}")[2])["error"] is None

    logs = json.loads(request(server, f"/api/jobs/{call.job_id}/logs")[2])
    assert "doubling 5" in logs["logs"]

    cancelled = json.loads(request(server, f"/api/jobs/{running.job_id}/cancel", method="POST")[2])
    assert cancelled["state"] == "cancelled"

    providers = json.loads(request(server, "/api/providers")[2])
    local = next(p for p in providers if p["name"] == "local")
    assert local["available"] and local["offers"][0]["price_per_hour"] == 0
    assert json.loads(request(server, "/api/quotas")[2]) == []
    assert json.loads(request(server, "/api/volumes")[2]) == []
    assert request(server, "/api/jobs/job-missing")[0] == 404
