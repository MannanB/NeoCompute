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
    assert status == 200 and b"<title>NeoCompute</title>" in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert request(server, "/api/jobs", token=None)[0] == 401
    assert request(server, "/api/jobs", token="wrong")[0] == 401
    assert request(server, "/api/jobs", host="evil.example:80")[0] == 403
    assert request(server, "/api/nope")[0] == 404
    assert server.url.endswith("/#token=t0ken")


def test_dashboard_api(server, local_only):
    call = double.spawn(5)
    call.get(timeout=30)
    with pytest.raises(KeyError):
        broken.remote()
    running = slow.spawn()

    summary = json.loads(request(server, "/api/summary")[2])
    assert summary["total_jobs"] == 3 and summary["running"] == 1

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
    spend = json.loads(request(server, "/api/spend?days=7")[2])
    assert spend["days"] == len(spend["daily"]) == 7 and spend["daily"][-1]["succeeded"] == 1
    (row,) = spend["groups"]["provider"]
    assert row["name"] == "local" and row["jobs"] == spend["totals"]["jobs"] == 3 and row["usd"] == 0
    credits = json.loads(request(server, "/api/credits")[2])
    assert {"provider": "local", "credits": [], "billing": None, "error": None} in credits
    assert json.loads(request(server, "/api/volumes")[2]) == []
    assert request(server, "/api/jobs/job-missing")[0] == 404


def test_a_provider_calling_exit_does_not_break_the_dashboard(server):
    """Some provider SDKs call exit() on missing credentials (Kaggle does); the page must keep working."""
    from neocompute.core.job import JobHandle
    from neocompute.core.state import get_store
    from neocompute.providers import register_provider
    from neocompute.providers.local import LocalProvider

    class Exiting(LocalProvider):
        name = "exiting"

        async def status(self, handle):
            raise SystemExit(1)

    register_provider("exiting", Exiting)
    store = get_store(get_config().state_dir)
    store.create_job("job-exits", provider="exiting", function="f")
    store.mark_submitted("job-exits", JobHandle(job_id="job-exits", provider="exiting", provider_job_id="1", data={}))
    server._last_refresh = 0.0
    status, _, body = request(server, "/api/jobs")
    assert status == 200 and any(j["job_id"] == "job-exits" for j in json.loads(body))
    assert request(server, "/api/summary")[0] == 200


def test_kaggle_without_credentials_raises_instead_of_exiting(monkeypatch, tmp_path):
    pytest.importorskip("kaggle")
    from kaggle.api.kaggle_api_extended import KaggleApi

    from neocompute.errors import ConfigError
    from neocompute.providers.kaggle import KaggleProvider

    monkeypatch.setattr(KaggleApi, "authenticate", lambda self: exit(1))
    with pytest.raises(ConfigError, match="Kaggle credentials not found"):
        KaggleProvider(tmp_path).api


# Overview, spend and prices (CLI and dashboard)


@pytest.fixture
def local_only(monkeypatch):
    """Prices and credits ask every ready provider; keep them to local so tests never reach real accounts."""
    monkeypatch.setattr("neocompute.admin.spending.available_providers", lambda: ["local"])
    monkeypatch.setattr("neocompute.admin.prices.available_providers", lambda: ["local"])


def test_cli_overview_spend_and_status_without_id(local_only):
    double.remote(2)
    with pytest.raises(KeyError):
        broken.remote()
    out = cli("overview").stdout
    assert "local" in out and cli("status").stdout == cli("overview").stdout
    for by, name in (("provider", "local"), ("function", "cli.double"), ("gpu", "CPU")):
        table = cli("spend", "--days", "7", "--by", by)
        assert table.exit_code == 0 and name in table.stdout
    data = json.loads(cli("spend", "--days", "7", "--json").stdout)
    assert (data["days"], data["totals"]["jobs"], data["totals"]["success_rate"]) == (7, 2, 0.5)
    assert cli("spend", "--by", "nope").exit_code == 1
    assert cli("jobs", "--state", "bogus").exit_code == 1


def test_cli_prices(local_only):
    listing = cli("prices")
    assert listing.exit_code == 0 and "CPU only" in listing.stdout
    cpu = cli("prices", "cpu", "--hours", "3")
    assert cpu.exit_code == 0 and "local" in cpu.stdout and "free" in cpu.stdout
    data = json.loads(cli("prices", "cpu", "--json").stdout)
    assert data["rows"][0]["provider"] == "local" and data["rows"][0]["your_usd"] == 0
    missing = cli("prices", "H100")
    assert missing.exit_code == 1 and "on offer: cpu" in missing.stderr
    assert cli("prices", "cpu", "--sort", "nope").exit_code == 1


def test_dashboard_prices_health_and_ranges(server, local_only):
    assert json.loads(request(server, "/api/health")[2])["ok"] is True
    data = json.loads(request(server, "/api/prices?gpu=cpu&hours=5")[2])
    assert data["query"]["hours"] == 5 and data["rows"][0]["provider"] == "local"
    assert data["choices"][0]["family"] == "cpu"
    assert json.loads(request(server, "/api/prices")[2])["query"]["gpu"] == "cpu"
    assert len(json.loads(request(server, "/api/spend")[2])["daily"]) == 30
    assert request(server, "/api/spend?days=abc")[0] == 400
    assert request(server, "/api/spend?days=nan")[0] == 400
    assert request(server, "/api/jobs?limit=-5")[0] == 200


def test_dashboard_cache_computes_once_for_concurrent_requests():
    from neocompute.dashboard import _Cache

    cache, calls = _Cache(), []

    def slow_compute():
        calls.append(1)
        time.sleep(0.2)
        return len(calls)

    results = []
    threads = [threading.Thread(target=lambda: results.append(cache.get("k", 60, slow_compute))) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [1] * 5 and len(calls) == 1
    assert cache.get("k", 60, slow_compute, force=True) == 2


def test_time_in_a_provider_queue_is_not_usage():
    """Kaggle queues kernels: waiting must not count as GPU hours, cost or allowance."""
    from datetime import datetime, timedelta, timezone

    from neocompute.core.job import JobHandle, JobState, JobStatus
    from neocompute.core.resources import ComputeOffer, GPUOffer
    from neocompute.core.state import get_store

    store = get_store(get_config().state_dir)
    gpu = ComputeOffer(provider="queued", name="t4", gpu=GPUOffer(type="T4", count=1), price_per_hour=1.0, quota="q")
    store.create_job("job-queued", provider="queued", function="f", offer=gpu, timeout=7200, quota_name="q", quota_rate=1.0)
    store.mark_submitted("job-queued", JobHandle(job_id="job-queued", provider="queued", provider_job_id="1", data={}))
    an_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    store._update("job-queued", created_at=an_hour_ago)

    queued = next(j for j in admin.list_jobs() if j["job_id"] == "job-queued")
    assert queued["queued_seconds"] >= 3590 and queued["cost_usd"] == 0 and queued["duration_seconds"] == 0
    assert admin.spend()["totals"]["gpu_hours"] == 0

    store.update_status("job-queued", JobStatus(state=JobState.RUNNING))
    started = store.get_job("job-queued").started_at
    assert started is not None
    store.update_status("job-queued", JobStatus(state=JobState.RUNNING))
    assert store.get_job("job-queued").started_at == started  # first sighting only

    store.update_status("job-queued", JobStatus(state=JobState.SUCCEEDED))
    done = store.get_job("job-queued")
    assert done.runtime_seconds < 60 and done.consumed < 60 / 3600  # from when it started, not the hour queued

    # Never seen running (queued, then finished between polls): the provider's own figure, not the queue.
    store.create_job("job-quick", provider="queued", function="f", offer=gpu, timeout=7200)
    store._update("job-quick", created_at=an_hour_ago)
    store.update_status("job-quick", JobStatus(state=JobState.SUCCEEDED, runtime_seconds=120))
    assert store.get_job("job-quick").runtime_seconds == 120


def test_kaggle_run_time_comes_from_its_log(tmp_path):
    import asyncio

    from neocompute.core.job import JobHandle
    from neocompute.providers.kaggle import KaggleProvider

    class Client:
        def kernels_status(self, slug):
            return type("R", (), {"status": "COMPLETE", "failure_message": None})()

        def kernels_logs(self, slug):
            return json.dumps([{"stream_name": "stdout", "time": 1.5, "data": "a"}, {"stream_name": "stdout", "time": 92.25, "data": "b"}])

    provider = KaggleProvider(tmp_path, api=Client())
    handle = JobHandle(job_id="job-k", provider="kaggle", provider_job_id="me/kernel", data={})
    status = asyncio.run(provider.status(handle))
    assert status.state.value == "succeeded" and status.runtime_seconds == 92.25
    Client.kernels_logs = lambda self, slug: "not json"
    assert asyncio.run(provider.status(handle)).runtime_seconds is None


def test_cli_init_and_bare_command(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setenv("NEOCOMPUTE_CONFIG", str(path))
    result = cli("init")
    assert result.exit_code == 0, result.stdout
    assert path.exists() and "wrote" in result.stdout
    assert "kaggle" in result.stdout and "ncpt login" in result.stdout
    path.write_text('provider = "local"\n')
    again = cli("init")
    assert "left as is" in again.stdout and path.read_text() == 'provider = "local"\n'

    bare = cli()
    assert bare.exit_code == 0 and "dashboard" in bare.stdout and "prices" in bare.stdout


def test_cli_logo_is_the_svg_mark():
    from pathlib import Path

    from neocompute import dashboard
    from neocompute.cli import ui as cli_module

    svg = (Path(__file__).parent.parent / "neocompute.svg").read_text()
    assert cli_module.BRAND.lower() in svg.lower()
    rows = cli_module._LOGO.splitlines()
    assert len(rows) == 6 and max(len(r) for r in rows) <= 32
    static = Path(dashboard.__file__).parent / "static"
    page = (static / "index.html").read_text()
    assert cli_module.BRAND in (static / "app.css").read_text()
    assert cli_module.BRAND_LIGHT.lower() in svg.lower()
    tones = cli_module._LOGO_TONES.splitlines()
    assert [len(t) for t in tones] == [len(r) for r in rows] and set("".join(tones)) <= set("ncm ")
    # The dashboard draws the same shape in the same two tones; regenerate it when the SVG changes.
    import re

    shape = re.search(r' d="([^"]+)"', svg).group(1)
    assert f'd="{shape}"' in page
    for stop in re.findall(r'<stop [^>]*/>', svg):
        assert stop in page


def test_dashboard_serves_its_font():
    server = make_server(port=0, token="secret")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        host, port = server.server_address[:2]
        with urllib.request.urlopen(f"http://{host}:{port}/fonts/manrope.woff2") as response:
            assert response.headers["Content-Type"] == "font/woff2"
            assert response.read(4) == b"wOF2"
        with urllib.request.urlopen(f"http://{host}:{port}/") as response:
            assert "font-src 'self'" in response.headers["Content-Security-Policy"]
            page = response.read().decode()
        assert "app.css" in page and "app.js" in page
        for name, kind in (("app.css", "text/css"), ("app.js", "text/javascript")):
            with urllib.request.urlopen(f"http://{host}:{port}/{name}") as response:
                assert response.headers["Content-Type"].startswith(kind)
                assert name != "app.css" or "/fonts/manrope.woff2" in response.read().decode()
        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(f"http://{host}:{port}/fonts/../__init__.py")
        assert missing.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


# Home


def test_set_home_replaces_storage_and_stays_above_tables(tmp_path):
    import tomllib

    path = tmp_path / "config.toml"
    path.write_text('provider = "auto"\nstorage = "s3://old"\n# home = "x"\n\n[providers.modal]\nmonthly_credits_usd = 30\n')
    admin.set_home("gs://bucket/nc", path)
    data = tomllib.loads(path.read_text())
    assert data["home"] == "gs://bucket/nc" and "storage" not in data
    assert data["providers"] == {"modal": {"monthly_credits_usd": 30}}

    path.write_text('provider = "auto"\n[providers.modal]\nmonthly_credits_usd = 30\n')
    admin.set_home("s3://b/p", path)
    data = tomllib.loads(path.read_text())
    assert data["home"] == "s3://b/p" and data["providers"]["modal"] == {"monthly_credits_usd": 30}

    fresh = tmp_path / "new" / "config.toml"
    admin.set_home(str(tmp_path / "dir"), fresh)
    assert tomllib.loads(fresh.read_text())["home"] == str(tmp_path / "dir")


def test_home_command_sets_checks_and_lists_reach(tmp_path, monkeypatch):
    config_file = tmp_path / "config.toml"
    monkeypatch.setenv("NEOCOMPUTE_CONFIG", str(config_file))
    result = cli("home", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert not data["configured"] and data["writable"] is True
    reach = {p["name"]: p for p in data["providers"]}
    assert reach["local"]["reaches_home"]

    result = cli("home", str(tmp_path / "myhome"))
    assert result.exit_code == 0, result.output
    assert "writable from this machine" in result.output
    assert load_config_file(config_file)["home"] == str(tmp_path / "myhome")


def test_providers_command_lists_everything():
    rows = {p["name"]: p for p in json.loads(cli("providers", "--json").output)}
    assert {"local", "ssh", "modal", "kaggle", "colab", "runpod"} <= set(rows)
    assert rows["local"]["home_problem"] is None
